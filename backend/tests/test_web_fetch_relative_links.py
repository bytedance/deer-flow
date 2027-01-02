"""Fetched HTML must preserve usable destinations in model-visible Markdown."""

import importlib
from ipaddress import ip_address
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urljoin

import pytest

from deerflow.community.browserless.browserless_client import BrowserlessFetchResult
from deerflow.utils.readability import ReadabilityExtractor

PAGE_URL = "https://example.com/docs/current"


def _article(links: str, *, head: str = "") -> str:
    paragraph = "<p>This article explains the documentation in detail, with enough ordinary prose for the real readability extractor to retain the content and its related references.</p>"
    return f"<html><head><title>Guide</title>{head}</head><body><article>{paragraph * 5}<p>{links}</p></article></body></html>"


@pytest.mark.parametrize("provider", ["jina_ai", "browserless", "infoquest"])
@pytest.mark.anyio
async def test_web_fetch_resolves_relative_links_through_real_extraction(monkeypatch, provider):
    module = importlib.import_module(f"deerflow.community.{provider}.tools")
    html = _article('<a href="../next">Next</a> <a href="/reference">Reference</a>')
    monkeypatch.setattr(module, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda name: None))
    if provider == "jina_ai":
        monkeypatch.setattr(module.JinaClient, "crawl", AsyncMock(return_value=html))
    elif provider == "infoquest":
        monkeypatch.setattr(module, "_get_infoquest_client", lambda: SimpleNamespace(fetch=AsyncMock(return_value=html)))
    else:
        client = SimpleNamespace(fetch_html_with_status=AsyncMock(return_value=BrowserlessFetchResult(html, "200", "OK")))
        monkeypatch.setattr(module, "_get_browserless_client", lambda name, cfg: client)
        monkeypatch.setattr(module, "_resolve_host_addresses", lambda host: [ip_address("93.184.216.34")])
        monkeypatch.setattr(module, "_validate_backend_base_url", lambda cfg: None)
    result = await module.web_fetch_tool.ainvoke({"url": PAGE_URL})
    assert "[Next](https://example.com/next)" in result
    assert "[Reference](https://example.com/reference)" in result


@pytest.mark.parametrize(
    ("destination", "expected"),
    [
        ("../next", "https://example.com/next"),
        ("/reference", "https://example.com/reference"),
        ("?page=2", "https://example.com/docs/current?page=2"),
        ("#section", "https://example.com/docs/current#section"),
        ("//cdn.example.com/file", "https://cdn.example.com/file"),
        ("https://other.example.com/file", "https://other.example.com/file"),
        ("mailto:help@example.com", "mailto:help@example.com"),
    ],
)
def test_extract_article_resolves_link_destinations(destination, expected):
    article = ReadabilityExtractor().extract_article(_article(f'<a href="{destination}">Reference</a>'), url=PAGE_URL)
    assert f"[Reference]({expected})" in article.to_markdown()


def test_extract_article_resolves_images_and_relative_document_base():
    article = ReadabilityExtractor().extract_article(
        _article('<a href="next">Next</a> <img src="images/chart.png" alt="Chart">', head='<base href="../assets/">'),
        url=PAGE_URL,
    )
    markdown = article.to_markdown()
    assert "[Next](https://example.com/assets/next)" in markdown
    assert "![Chart](https://example.com/assets/images/chart.png)" in markdown


def test_extract_article_without_url_preserves_legacy_relative_links(monkeypatch):
    # Exercise the real Python fallback even on hosts with a working Node bridge.
    monkeypatch.setattr("deerflow.utils.readability._readability_js_available", lambda: False)
    article = ReadabilityExtractor().extract_article(_article('<a href="../next">Next</a>'))
    assert "[Next](../next)" in article.to_markdown()


@pytest.mark.parametrize("url", [None, PAGE_URL])
@pytest.mark.parametrize("head", ['<script>const example = "<body>Sample body";</script>', "<!-- <body>Sample body -->"])
def test_python_fallback_uses_document_body_and_ignores_head_examples(monkeypatch, url, head):
    monkeypatch.setattr("deerflow.utils.readability._readability_js_available", lambda: False)
    article = ReadabilityExtractor().extract_article(_article('<a href="../next">Next</a>', head=head), url=url)
    markdown = article.to_markdown()
    assert "Sample body" not in markdown
    assert markdown.count("Guide") == 1
    assert f"[Next]({urljoin(url or '', '../next')})" in markdown


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("https://cdn.example.com/assets/", "https://cdn.example.com/assets/next"),
        ("//cdn.example.com/assets/", "https://cdn.example.com/assets/next"),
        ("ftp://files.example.com/assets/", "ftp://files.example.com/assets/next"),
    ],
)
def test_extract_article_uses_first_document_base(base, expected):
    article = ReadabilityExtractor().extract_article(
        _article('<a href="next">Next</a>', head=f'<base href="{base}"><base href="https://other.example.com/">'),
        url=PAGE_URL,
    )
    assert f"[Next]({expected})" in article.to_markdown()


def test_python_extraction_fallback_preserves_article_text(monkeypatch):
    import subprocess

    from deerflow.utils import readability

    original = readability.simple_json_from_html_string

    def extract(html, *, use_readability):
        if use_readability:
            raise subprocess.CalledProcessError(1, "node")
        return original(html, use_readability=False)

    monkeypatch.setattr(readability, "simple_json_from_html_string", extract)
    monkeypatch.setattr(readability, "_readabilipy_have_node", lambda: True)
    monkeypatch.setattr(readability, "_readability_js_launch_failed", False)
    monkeypatch.setattr(readability, "_readability_js_available_cached", None)
    article = ReadabilityExtractor().extract_article(_article('<a href="../next">Next</a>'), url=PAGE_URL)
    # The existing Python fallback strips link markup; preserve its text contract.
    assert "Next" in article.to_markdown()
    assert "This article explains the documentation" in article.to_markdown()


@pytest.mark.parametrize("base", ["http://[broken", "data:text/plain,invalid", "javascript:void(0)", "about:blank", "mailto:help@example.com", "blob:https://example.com/id"])
def test_invalid_document_base_does_not_lose_valid_relative_links(base):
    article = ReadabilityExtractor().extract_article(
        _article('<a href="../next">Next</a>', head=f'<base href="{base}">'),
        url=PAGE_URL,
    )
    assert "[Next](https://example.com/next)" in article.to_markdown()


@pytest.mark.parametrize(
    "fragment",
    [
        "<b>Bold <i>mixed</b> italics</i>",
        "<p>Before<div>Block</div>after</p>",
        "<table>Outside<tr><td>Cell</td></tr></table>",
        '<a href="https://example.com/next">Outer <a href="https://example.com/inner">Inner</a> Tail</a>',
    ],
)
def test_url_resolution_preserves_malformed_markup_extraction(fragment):
    html = _article(fragment + '<a href="../next">Next</a>')
    extractor = ReadabilityExtractor()
    assert extractor.extract_article(html, url=PAGE_URL).to_markdown() == extractor.extract_article(html).to_markdown().replace("(../next)", "(https://example.com/next)")


def test_document_base_skips_target_only_base():
    html = _article('<a href="next">Next</a>', head='<base target="_blank"><base href="https://cdn.example.com/assets/">')
    assert "[Next](https://cdn.example.com/assets/next)" in ReadabilityExtractor().extract_article(html, url=PAGE_URL).to_markdown()


@pytest.mark.parametrize("destination", ["href=../next", "HREF='../next'", 'href="../next?x=1&amp;y=2"', 'href = "../next" href="/ignored"'])
def test_rewriter_changes_only_destination_values(destination):
    from deerflow.utils.readability import _resolve_html_urls

    html = """<!-- <a href="/comment"> -->\n<script>const sample = "<a href=/script>";</script>\n""" + f"<p><b>Misnested <i>text</b> tail</i> <a {destination}>Next</a></p>"
    result = _resolve_html_urls(html, PAGE_URL)
    assert result.startswith(html[: html.index("<p>")])
    assert "<p><b>Misnested <i>text</b> tail</i>" in result
    assert '"https://example.com/next' in result
    if 'href="/ignored"' in html:
        assert 'href="/ignored"' in result


@pytest.mark.parametrize("tag", ["textarea", "title", "xmp", "iframe", "noembed", "noframes"])
def test_rewriter_preserves_link_examples_in_text_elements(tag):
    from deerflow.utils.readability import _resolve_html_urls

    example = f'<{tag}><a href="/literal">Example</a></{tag}>'
    html = example + '<a href="../next">Next</a>'
    assert _resolve_html_urls(html, PAGE_URL) == example + '<a href="https://example.com/next">Next</a>'


@pytest.mark.parametrize("attribute", ["href", 'href=""', "href=''", 'href href="/ignored"'])
def test_empty_destination_uses_document_base(attribute):
    from deerflow.utils.readability import _resolve_html_urls

    html = f"<a {attribute}>Current</a>"
    assert f'href="{PAGE_URL}"' in _resolve_html_urls(html, PAGE_URL)


def test_textarea_with_script_example_does_not_hide_following_links():
    from deerflow.utils.readability import _resolve_html_urls

    example = '<textarea><script><a href="/literal"></textarea>'
    html = example + '<a href="../next">Next</a>'
    assert _resolve_html_urls(html, PAGE_URL) == example + '<a href="https://example.com/next">Next</a>'


def test_pages_without_base_skip_html5_tree_construction(monkeypatch):
    from deerflow.utils import readability

    def unexpected_parse(*args, **kwargs):
        pytest.fail("A page without a base prefix must not build an HTML5 tree")

    monkeypatch.setattr(readability, "BeautifulSoup", unexpected_parse)
    html = '<p>Guide</p><a href="../next">Next</a>'
    assert readability._resolve_html_urls(html, PAGE_URL) == '<p>Guide</p><a href="https://example.com/next">Next</a>'


@pytest.mark.parametrize(
    "head",
    [
        '<BaSe href="https://cdn.example.com/">',
        '<!-- <base href="/ignored/"> --><BASE href="https://cdn.example.com/">',
    ],
)
def test_base_precheck_retains_case_insensitive_tree_selection(head):
    from deerflow.utils.readability import _resolve_html_urls

    html = _article('<a href="next">Next</a>', head=head)
    assert '<a href="https://cdn.example.com/next">Next</a>' in _resolve_html_urls(html, PAGE_URL)


@pytest.mark.parametrize(
    "head",
    [
        '<!-- <base href="/ignored/"> -->',
        """<script>const sample = '<base href="/ignored/">';</script>""",
        '<title>Example &lt;base href="/ignored/"&gt;</title>',
    ],
)
def test_base_precheck_false_positives_do_not_override_page_url(head):
    from deerflow.utils.readability import _resolve_html_urls

    html = _article('<a href="../next">Next</a>', head=head)
    assert '<a href="https://example.com/next">Next</a>' in _resolve_html_urls(html, PAGE_URL)


@pytest.mark.parametrize("url", [None, PAGE_URL])
def test_falls_back_when_extraction_returns_unextracted_document(monkeypatch, url):
    """A raw extraction result uses the source body with or without a URL."""
    import deerflow.utils.readability as R

    monkeypatch.setattr(
        R,
        "simple_json_from_html_string",
        lambda html, use_readability=True: {"title": "Guide", "content": html},
    )
    article = R.ReadabilityExtractor().extract_article(_article('<a href="../next">Next</a> <a href="/reference">Reference</a>'), url=url)
    md = article.to_markdown()
    assert md.count("Guide") == 1
    assert f"[Next]({urljoin(url or '', '../next')})" in md
    assert f"[Reference]({urljoin(url or '', '/reference')})" in md


@pytest.mark.parametrize("url", [None, PAGE_URL])
@pytest.mark.parametrize("decoration", ["", "<svg><title>Chart</title></svg>", "<!-- <body>Example</body> -->", '<script>const example = "<body>";</script>', "<svg><foreignObject><body>Chart</body></foreignObject></svg>"])
def test_link_free_article_with_link_bearing_chrome_does_not_fall_back(monkeypatch, url, decoration):
    """A legitimately link-free article whose page chrome has links must NOT
    trigger the unextracted-document fallback — Readability correctly strips
    the chrome, and the article body genuinely has no links."""
    import deerflow.utils.readability as R

    prose = "Long enough prose for the readability extractor to retain this as content. "
    html = f'<html><head><title>Guide</title></head><body><nav><a href="/home">Home</a> <a href="/about">About</a></nav><article><p>{prose * 4}</p>{decoration}</article></body></html>'

    extracted_content = f"<div><p>{prose * 4}</p>{decoration}</div>"

    def fake_extract(html, use_readability=True):
        return {"title": "Guide", "content": extracted_content}

    monkeypatch.setattr(R, "simple_json_from_html_string", fake_extract)
    article = R.ReadabilityExtractor().extract_article(html, url=url)
    md = article.to_markdown()
    assert article.html_content == extracted_content
    assert "Long enough prose" in md
    assert "[Home](https://example.com/home)" not in md
    assert "[About](https://example.com/about)" not in md


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            '<img src="images/chart.png" srcset="images/small.png 480w, images/large.png 800w" alt="Chart">',
            '<img src="https://example.com/docs/images/chart.png" srcset="https://example.com/docs/images/small.png 480w, https://example.com/docs/images/large.png 800w" alt="Chart">',
        ),
        (
            '<picture><source srcset="images/wide.webp 1200w"><img src="images/fallback.png" alt="Chart"></picture>',
            '<picture><source srcset="https://example.com/docs/images/wide.webp 1200w"><img src="https://example.com/docs/images/fallback.png" alt="Chart"></picture>',
        ),
        (
            '<img srcset="data:image/png;base64,iVBORw0KGgo= 1x, images/retina.png 2x" alt="Chart">',
            '<img srcset="data:image/png;base64,iVBORw0KGgo= 1x, https://example.com/docs/images/retina.png 2x" alt="Chart">',
        ),
        # Already-absolute candidates keep their original spelling and spacing.
        (
            '<img srcset="https://cdn.example.com/a.png 1x,  https://cdn.example.com/b.png 2x" alt="Chart">',
            '<img srcset="https://cdn.example.com/a.png 1x,  https://cdn.example.com/b.png 2x" alt="Chart">',
        ),
        # Browsers use the first duplicate attribute; later ones stay untouched.
        (
            '<img srcset="images/first.png 1x" srcset="images/ignored.png 2x" alt="Chart">',
            '<img srcset="https://example.com/docs/images/first.png 1x" srcset="images/ignored.png 2x" alt="Chart">',
        ),
    ],
)
def test_rewriter_resolves_srcset_candidates(html, expected):
    from deerflow.utils.readability import _resolve_html_urls

    assert _resolve_html_urls(html, PAGE_URL) == expected


def test_rewriter_srcset_preserves_query_params_on_absolute_candidates():
    from deerflow.utils.readability import _resolve_html_urls

    html = '<img srcset="https://cdn.example/images/a.png?w=300&region=1 1x, images/b.png 2x">'
    assert _resolve_html_urls(html, PAGE_URL) == (
        '<img srcset="https://cdn.example/images/a.png?w=300&amp;region=1 1x, '
        'https://example.com/docs/images/b.png 2x">'
    )


def test_rewriter_srcset_malformed_candidate_does_not_block_siblings():
    from deerflow.utils.readability import _resolve_html_urls

    html = '<img srcset="a.png 1x, http://[bad/img.png 2x, b.png 3x">'
    assert _resolve_html_urls(html, PAGE_URL) == (
        '<img srcset="https://example.com/docs/a.png 1x, http://[bad/img.png 2x, '
        'https://example.com/docs/b.png 3x">'
    )
