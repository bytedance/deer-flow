"""Unit tests for the DDGS community web search tool."""

import json
import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from deerflow.community.ddg_search import tools


@pytest.mark.parametrize(
    ("configured_limit", "env_value", "call_args", "expected_count", "warns"),
    [
        pytest.param("$DDG_TEST_MAX_RESULTS", "3", {"max_results": 2}, 3, False, id="environment-variable"),
        pytest.param("3", "3", {"max_results": 2}, 3, False, id="numeric-string"),
        pytest.param(3, "3", {"max_results": 2}, 3, False, id="integer-config"),
        pytest.param(None, "3", {"max_results": 2}, 2, False, id="call-argument"),
        pytest.param(None, "3", {}, 5, False, id="default"),
        pytest.param("$DDG_TEST_MAX_RESULTS", "abc", {"max_results": 2}, 5, True, id="invalid-env"),
        pytest.param("$DDG_TEST_MAX_RESULTS", "", {"max_results": 2}, 5, True, id="empty-env"),
        pytest.param("$DDG_TEST_MAX_RESULTS", "3.5", {"max_results": 2}, 5, True, id="fractional-env"),
        pytest.param(3.5, "3", {"max_results": 2}, 5, True, id="fractional-config"),
        pytest.param(True, "3", {"max_results": 2}, 5, True, id="boolean-config"),
        pytest.param("$DDG_TEST_MAX_RESULTS", "0", {"max_results": 2}, 5, True, id="zero-env"),
        pytest.param("$DDG_TEST_MAX_RESULTS", "-2", {"max_results": 2}, 5, True, id="negative-env"),
        pytest.param(0, "3", {}, 5, True, id="zero-config"),
        pytest.param(-2, "3", {}, 5, True, id="negative-config"),
        pytest.param([], "3", {}, 5, True, id="invalid-config-type"),
        pytest.param(None, "3", {"max_results": 0}, 5, True, id="zero-call-argument"),
        pytest.param(None, "3", {"max_results": -2}, 5, True, id="negative-call-argument"),
    ],
)
def test_web_search_tool_max_results_with_real_ddgs(monkeypatch, caplog, configured_limit, env_value, call_args, expected_count, warns) -> None:
    """Exercise SDK count arithmetic and slicing without contacting search engines."""
    from ddgs.ddgs import DDGS
    from ddgs.results import TextResult

    from deerflow.config.app_config import AppConfig
    from deerflow.config.tool_config import ToolConfig

    monkeypatch.setenv("DDG_TEST_MAX_RESULTS", env_value)
    caplog.set_level(logging.WARNING, logger=tools.__name__)
    raw_config = {"name": "web_search", "group": "web", "use": "deerflow.community.ddg_search.tools:web_search_tool"}
    if configured_limit is not None:
        raw_config["max_results"] = configured_limit
    tool_config = ToolConfig.model_validate(AppConfig.resolve_env_variables(raw_config))
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda name: tool_config))

    rows = [TextResult(title=f"Result {i}", href=f"https://example.com/{i}", body=f"Snippet {i}") for i in range(10)]
    engine = SimpleNamespace(provider="offline", name="offline", search=MagicMock(return_value=rows))
    monkeypatch.setattr(DDGS, "_get_network_client", lambda self: None)
    monkeypatch.setattr(DDGS, "_get_engines", lambda self, category, backend: [engine])

    parsed = json.loads(tools.web_search_tool.invoke({"query": "Result", **call_args}))

    assert "error" not in parsed
    assert parsed["total_results"] == len(parsed["results"]) == expected_count
    assert all(result["url"].startswith("https://example.com/") for result in parsed["results"])
    engine.search.assert_called_once()
    warnings = [record for record in caplog.records if record.name == tools.__name__ and record.levelno == logging.WARNING]
    assert len(warnings) == int(warns)
    if warns:
        assert "max_results" in warnings[0].getMessage()
        assert "using default 5" in warnings[0].getMessage()


def test_resolve_ddgs_region_maps_worldwide_chinese_query_for_wikipedia() -> None:
    assert tools._resolve_ddgs_region("\u4e16\u754c\u676f\u65b0\u95fb 2026", "wt-wt", "auto") == "cn-zh"


def test_resolve_ddgs_region_uses_english_fallback_for_worldwide_query() -> None:
    assert tools._resolve_ddgs_region("latest world cup news", "wt-wt", "auto") == "us-en"


def test_resolve_ddgs_region_preserves_worldwide_for_non_wikipedia_backend() -> None:
    assert tools._resolve_ddgs_region("latest world cup news", "wt-wt", "duckduckgo") == "wt-wt"


def test_resolve_ddgs_region_maps_common_ddg_locale_aliases() -> None:
    assert tools._resolve_ddgs_region("\u65e5\u672c \u30cb\u30e5\u30fc\u30b9", "jp-jp", "auto") == "jp-ja"
    assert tools._resolve_ddgs_region("\ud55c\uad6d \ub274\uc2a4", "kr-kr", "auto") == "kr-ko"
    assert tools._resolve_ddgs_region("\u53f0\u7063\u65b0\u805e", "tw-tzh", "auto") == "tw-zh"


def test_search_text_passes_wikipedia_safe_region_to_ddgs(monkeypatch) -> None:
    calls = {}

    class FakeDDGS:
        def __init__(self, timeout: int) -> None:
            calls["timeout"] = timeout

        def text(self, query: str, **kwargs):
            calls["query"] = query
            calls.update(kwargs)
            return [{"title": "Result", "href": "https://example.com", "body": "Snippet"}]

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=FakeDDGS))

    results = tools._search_text("\u4e16\u754c\u676f\u65b0\u95fb 2026", backend="auto")

    assert results == [{"title": "Result", "href": "https://example.com", "body": "Snippet"}]
    assert calls["timeout"] == 30
    assert calls["region"] == "cn-zh"
    assert calls["backend"] == "auto"
    assert "timelimit" not in calls


@pytest.mark.parametrize(
    ("time_range", "expected_timelimit"),
    [
        ("day", "d"),
        ("week", "w"),
        ("month", "m"),
        ("year", "y"),
    ],
)
def test_search_text_maps_time_range_to_ddgs_timelimit(monkeypatch, time_range: str, expected_timelimit: str) -> None:
    calls = {}

    class FakeDDGS:
        def __init__(self, timeout: int) -> None:
            calls["timeout"] = timeout

        def text(self, query: str, **kwargs):
            calls["query"] = query
            calls.update(kwargs)
            return [{"title": "Result", "href": "https://example.com", "body": "Snippet"}]

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=FakeDDGS))

    results = tools._search_text("latest release", backend="duckduckgo", time_range=time_range)

    assert results == [{"title": "Result", "href": "https://example.com", "body": "Snippet"}]
    assert calls["timelimit"] == expected_timelimit


def test_search_text_time_range_replaces_auto_with_filter_capable_backends(monkeypatch) -> None:
    calls = {}

    class FakeDDGS:
        def __init__(self, timeout: int) -> None:
            calls["timeout"] = timeout

        def text(self, query: str, **kwargs):
            calls.update(kwargs)
            return []

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=FakeDDGS))

    tools._search_text("latest release", backend="auto", time_range="week")

    assert calls["backend"] == "brave,duckduckgo,yahoo"
    assert calls["region"] == "wt-wt"
    assert calls["timelimit"] == "w"


@pytest.mark.parametrize(
    ("configured_backend", "expected_backend"),
    [
        ("wikipedia,duckduckgo,yandex", "duckduckgo"),
        ("wikipedia", "brave,duckduckgo,yahoo"),
        ("all", "brave,duckduckgo,yahoo"),
    ],
)
def test_search_text_time_range_excludes_explicit_filter_agnostic_backends(
    monkeypatch,
    configured_backend: str,
    expected_backend: str,
) -> None:
    calls = {}

    class FakeDDGS:
        def __init__(self, timeout: int) -> None:
            calls["timeout"] = timeout

        def text(self, query: str, **kwargs):
            calls.update(kwargs)
            return []

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=FakeDDGS))

    tools._search_text("latest release", backend=configured_backend, time_range="day")

    assert calls["backend"] == expected_backend


def test_web_search_tool_reads_ddgs_options_from_config() -> None:
    with patch("deerflow.community.ddg_search.tools.get_app_config") as mock_config:
        tool_config = MagicMock()
        tool_config.model_extra = {
            "max_results": 3,
            "region": "us-en",
            "safesearch": "off",
            "backend": "auto",
        }
        mock_config.return_value.get_tool_config.return_value = tool_config

        with patch("deerflow.community.ddg_search.tools._search_text") as mock_search:
            mock_search.return_value = [{"title": "Result", "href": "https://example.com", "body": "Snippet"}]

            result = tools.web_search_tool.invoke({"query": "latest news", "max_results": 8, "time_range": "week"})
            parsed = json.loads(result)

    assert parsed["total_results"] == 1
    mock_search.assert_called_once_with(
        query="latest news",
        max_results=3,
        region="us-en",
        safesearch="off",
        backend="auto",
        time_range="week",
    )


def test_web_search_tool_reports_search_failure_instead_of_no_results(monkeypatch, caplog) -> None:
    """A failed search must not masquerade as a genuinely empty result set."""

    class FailingDDGS:
        def __init__(self, timeout: int) -> None:
            self.timeout = timeout

        def text(self, query: str, **kwargs):
            msg = "HTTP 429 Too Many Requests"
            raise RuntimeError(msg)

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=FailingDDGS))
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda name: None))
    caplog.set_level(logging.ERROR, logger=tools.__name__)

    parsed = json.loads(tools.web_search_tool.invoke({"query": "latest news"}))

    assert parsed["query"] == "latest news"
    assert "No results found" not in parsed["error"]
    assert "429" in parsed["error"]
    assert any(record.getMessage().startswith("DuckDuckGo search failed") for record in caplog.records)


def test_web_search_tool_reports_missing_ddgs_dependency(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "ddgs", None)
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda name: None))

    parsed = json.loads(tools.web_search_tool.invoke({"query": "latest news"}))

    assert "not installed" in parsed["error"]


def test_web_search_tool_reports_client_initialization_failure(monkeypatch, caplog) -> None:
    """A DDGS client that fails to construct must not escape as a raw exception."""

    class BrokenInitDDGS:
        def __init__(self, timeout: int) -> None:
            msg = "client setup failed: invalid proxy configuration"
            raise RuntimeError(msg)

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=BrokenInitDDGS))
    monkeypatch.setattr(tools, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda name: None))
    caplog.set_level(logging.ERROR, logger=tools.__name__)

    parsed = json.loads(tools.web_search_tool.invoke({"query": "latest news"}))

    assert parsed["query"] == "latest news"
    assert parsed["error"] == "DuckDuckGo search failed: RuntimeError: client setup failed: invalid proxy configuration"
    assert any(record.getMessage().startswith("DuckDuckGo search failed") for record in caplog.records)


def test_search_text_raises_on_execution_failure(monkeypatch) -> None:
    from ddgs.exceptions import DDGSException

    class FailingDDGS:
        def __init__(self, timeout: int) -> None:
            self.timeout = timeout

        def text(self, query: str, **kwargs):
            raise DDGSException("TimeoutException: search timed out")

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=FailingDDGS))

    with pytest.raises(tools.DDGSearchError, match="timed out"):
        tools._search_text("latest news")


def test_search_text_reports_client_initialization_failure(monkeypatch) -> None:
    """Constructing DDGS can already fail; it must raise DDGSearchError, not leak."""

    class BrokenInitDDGS:
        def __init__(self, timeout: int) -> None:
            msg = "client setup failed: invalid proxy configuration"
            raise RuntimeError(msg)

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=BrokenInitDDGS))

    with pytest.raises(tools.DDGSearchError, match="client setup failed: invalid proxy configuration"):
        tools._search_text("latest news")


def test_search_text_keeps_sdk_no_results_sentinel_empty(monkeypatch) -> None:
    from ddgs.exceptions import DDGSException

    class EmptyDDGS:
        def __init__(self, timeout: int) -> None:
            self.timeout = timeout

        def text(self, query: str, **kwargs):
            raise DDGSException("No results found.")

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=EmptyDDGS))

    assert tools._search_text("latest news") == []


def test_search_text_treats_only_the_exact_sdk_sentinel_as_empty(monkeypatch) -> None:
    """A failure message that merely embeds the sentinel phrase stays an error."""
    from ddgs.exceptions import DDGSException

    class AmbiguousDDGS:
        def __init__(self, timeout: int) -> None:
            self.timeout = timeout

        def text(self, query: str, **kwargs):
            raise DDGSException("No results found for 'latest news': HTTP 429")

    monkeypatch.setitem(sys.modules, "ddgs", SimpleNamespace(DDGS=AmbiguousDDGS))

    with pytest.raises(tools.DDGSearchError, match="429"):
        tools._search_text("latest news")


def _run_web_search_with_filters(
    monkeypatch,
    extra: dict | None,
    rows: list[dict],
    query: str = "news",
    error: Exception | None = None,
) -> tuple[dict, MagicMock]:
    config = SimpleNamespace(model_extra=extra) if extra is not None else None
    app_config = SimpleNamespace(get_tool_config=MagicMock(return_value=config))
    search = MagicMock(side_effect=error) if error is not None else MagicMock(return_value=rows)
    monkeypatch.setattr(tools, "get_app_config", lambda: app_config)
    monkeypatch.setattr(tools, "_search_text", search)

    result = json.loads(tools.web_search_tool.invoke({"query": query}))

    app_config.get_tool_config.assert_called_once_with("web_search")
    return result, search


@pytest.mark.parametrize("extra", [None, {}, {"include_domains": [], "exclude_domains": []}])
def test_empty_domain_filters_preserve_request_and_envelope(monkeypatch, extra) -> None:
    rows = [
        {"title": "First", "href": "https://example.com/a", "body": "one"},
        {"title": "Second", "link": "https://other.com/b", "snippet": "two"},
    ]
    result, search = _run_web_search_with_filters(monkeypatch, extra, rows)

    assert result == {
        "query": "news",
        "total_results": 2,
        "results": [
            {"title": "First", "url": "https://example.com/a", "content": "one"},
            {"title": "Second", "url": "https://other.com/b", "content": "two"},
        ],
    }
    search.assert_called_once_with(query="news", max_results=5, region="wt-wt", safesearch="moderate", backend="auto", time_range=None)


@pytest.mark.parametrize("extra", [None, {}, {"include_domains": [], "exclude_domains": []}])
def test_empty_upstream_without_filters_keeps_no_results_error(monkeypatch, extra) -> None:
    result, _ = _run_web_search_with_filters(monkeypatch, extra, [])
    assert result == {"error": "No results found", "query": "news"}


@pytest.mark.parametrize("rows", [[], [{"title": "Outside", "href": "https://outside.com"}]])
def test_empty_upstream_or_fully_filtered_results_return_success(monkeypatch, rows) -> None:
    result, _ = _run_web_search_with_filters(monkeypatch, {"include_domains": ["example.com"]}, rows)
    assert result == {"query": "news", "total_results": 0, "results": []}


def test_domain_filters_are_stable_and_exclude_takes_precedence(monkeypatch) -> None:
    rows = [
        {"title": "Python", "href": "https://docs.python.org/3/", "body": "docs"},
        {"title": "MDN", "href": "https://developer.mozilla.org/en-US/", "body": "mdn"},
        {"title": "Allowed", "href": "https://sub.example.com/a", "body": "allowed"},
        {"title": "Excluded", "href": "https://bad.example.com/a", "body": "excluded"},
        {"title": "Suffix", "href": "https://notexample.com", "body": "suffix"},
        {"title": "IDNA", "href": "https://xn--bcher-kva.de/a", "body": "idna"},
        {"title": "IDNA2008", "href": "https://xn--strae-oqa.example/a", "body": "idna2008"},
    ]
    extra = {
        "include_domains": ["docs.python.org", "developer.mozilla.org", "example.com", "bücher.de", "straße.example"],
        "exclude_domains": ["bad.example.com"],
    }
    result, search = _run_web_search_with_filters(monkeypatch, extra, rows)

    assert [row["title"] for row in result["results"]] == ["Python", "MDN", "Allowed", "IDNA", "IDNA2008"]
    assert result["results"][0] == {"title": "Python", "url": "https://docs.python.org/3/", "content": "docs"}
    assert result["total_results"] == 5
    search.assert_called_once()


@pytest.mark.parametrize(
    ("domain", "result_url"),
    [
        ("ΤΕΛΟΣ-2026.example", "https://xn---2026-09d6b6azbg.example/a"),
        ("xn---2026-09d6b6azbg.example", "https://ΤΕΛΟΣ-2026.example/a"),
        ("ab--docs.example.com", "https://ab--docs.example.com/a"),
    ],
)
def test_domain_filters_preserve_uts46_casing_and_ascii_compatibility(monkeypatch, domain: str, result_url: str) -> None:
    rows = [{"title": "Match", "href": result_url}]
    result, search = _run_web_search_with_filters(monkeypatch, {"include_domains": [domain]}, rows)

    assert result == {"query": "news", "total_results": 1, "results": [{"title": "Match", "url": result_url, "content": ""}]}
    search.assert_called_once()


def test_filtering_does_not_add_a_local_max_results_slice(monkeypatch) -> None:
    rows = [{"title": f"Result {index}", "href": f"https://sub{index}.example.com"} for index in range(3)]
    result, search = _run_web_search_with_filters(monkeypatch, {"include_domains": ["example.com"], "max_results": 1}, rows)

    assert result["total_results"] == 3
    assert [row["title"] for row in result["results"]] == ["Result 0", "Result 1", "Result 2"]
    search.assert_called_once_with(query="news", max_results=1, region="wt-wt", safesearch="moderate", backend="auto", time_range=None)


def test_malformed_url_behavior_changes_only_when_filtering(monkeypatch) -> None:
    rows = [{"title": "Malformed", "href": "not a URL"}]
    unfiltered, _ = _run_web_search_with_filters(monkeypatch, {}, rows)
    filtered, _ = _run_web_search_with_filters(monkeypatch, {"exclude_domains": ["blocked.com"]}, rows)

    assert unfiltered["total_results"] == 1
    assert unfiltered["results"][0]["url"] == ""
    assert filtered == {"query": "news", "total_results": 0, "results": []}


def test_href_fallback_only_applies_when_the_key_is_missing(monkeypatch) -> None:
    rows = [
        {"title": "Link only", "link": "https://example.com/link"},
        {"title": "None href", "href": None, "link": "https://example.com/none"},
        {"title": "Empty href", "href": "", "link": "https://example.com/empty"},
    ]
    result, _ = _run_web_search_with_filters(monkeypatch, {"include_domains": ["example.com"]}, rows)

    assert result["results"] == [{"title": "Link only", "url": "https://example.com/link", "content": ""}]


@pytest.mark.parametrize(
    ("extra", "secret"),
    [
        ({"include_domains": 5}, "5"),
        ({"include_domains": None}, "None"),
        ({"exclude_domains": ["https://private.example/secret"]}, "private.example"),
    ],
)
def test_invalid_domain_filters_fail_before_search_without_disclosure(monkeypatch, caplog, extra, secret) -> None:
    caplog.set_level(logging.ERROR, logger=tools.__name__)
    query = "private-search-text"
    result, search = _run_web_search_with_filters(monkeypatch, extra, [], query=query)

    field = next(iter(extra))
    assert field in result["error"]
    assert result["query"] == query
    assert query not in result["error"]
    assert secret not in result["error"]
    search.assert_not_called()
    assert len(caplog.records) == 1
    assert caplog.records[0].name == tools.__name__
    assert caplog.records[0].levelname == "ERROR"
    assert field in caplog.text
    assert query not in caplog.text
    assert secret not in caplog.text


def test_search_failure_with_filters_stays_an_error(monkeypatch) -> None:
    result, search = _run_web_search_with_filters(
        monkeypatch,
        {"include_domains": ["example.com"]},
        [],
        error=tools.DDGSearchError("provider unavailable"),
    )

    search.assert_called_once()
    assert result["query"] == "news"
    assert "provider unavailable" in result["error"]
    assert "results" not in result


def test_domain_filters_do_not_change_model_schema(monkeypatch) -> None:
    result, _ = _run_web_search_with_filters(monkeypatch, {"include_domains": ["example.com"]}, [])
    assert result["total_results"] == 0
    assert set(tools.web_search_tool.args_schema.model_json_schema()["properties"]) == {"query", "max_results", "time_range"}
