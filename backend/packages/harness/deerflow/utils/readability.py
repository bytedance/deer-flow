import logging
import re
import subprocess
from html import escape, unescape
from html.parser import HTMLParser
from threading import Lock
from urllib.parse import urljoin, urlparse, uses_relative

from bs4 import BeautifulSoup
from markdownify import markdownify as md
from readabilipy import simple_json_from_html_string

logger = logging.getLogger(__name__)

try:
    from readabilipy.simple_json import have_node as _readabilipy_have_node
except ImportError:  # pragma: no cover - compatibility with future readabilipy layouts
    logger.warning(
        "Cannot import readabilipy's Node availability probe; attempting Readability.js extraction directly",
        exc_info=True,
    )
    _readabilipy_have_node = None

_readability_js_launch_failed = False
_readability_js_available_cached: bool | None = None
_readability_js_probe_lock = Lock()


def _readability_js_available() -> bool:
    """Cache whether the optional Node extractor can be used."""
    global _readability_js_available_cached

    if _readability_js_launch_failed:
        return False
    if _readabilipy_have_node is None:
        return True
    if _readability_js_available_cached is not None:
        return _readability_js_available_cached
    with _readability_js_probe_lock:
        if _readability_js_launch_failed:
            return False
        if _readability_js_available_cached is not None:
            return _readability_js_available_cached
        try:
            _readability_js_available_cached = bool(_readabilipy_have_node())
        except (subprocess.SubprocessError, OSError, ValueError):
            logger.warning("Readability.js availability probe failed; using the Python fallback", exc_info=True)
            _readability_js_available_cached = False
            return False
        if not _readability_js_available_cached:
            logger.warning("Readability.js is unavailable; using the Python fallback")
        return _readability_js_available_cached


class Article:
    url: str

    def __init__(self, title: str, html_content: str, url: str | None = None):
        self.title = title
        self.html_content = html_content
        self.url = url or ""

    def to_markdown(self, including_title: bool = True) -> str:
        markdown = ""
        if including_title:
            markdown += f"# {self.title}\n\n"

        if self.html_content is None or not str(self.html_content).strip():
            markdown += "*No content available*\n"
        else:
            markdown += md(self.html_content)

        return markdown

    def to_message(self) -> list[dict]:
        image_pattern = r"!\[.*?\]\((.*?)\)"

        content: list[dict[str, str]] = []
        markdown = self.to_markdown()

        if not markdown or not markdown.strip():
            return [{"type": "text", "text": "No content available"}]

        parts = re.split(image_pattern, markdown)

        for i, part in enumerate(parts):
            if i % 2 == 1:
                image_url = urljoin(self.url, part.strip())
                content.append({"type": "image_url", "image_url": {"url": image_url}})
            else:
                text_part = part.strip()
                if text_part:
                    content.append({"type": "text", "text": text_part})

        # If after processing all parts, content is still empty, provide a fallback message.
        if not content:
            content = [{"type": "text", "text": "No content available"}]

        return content


_BASE_TAG_RE = re.compile(r"<base", re.IGNORECASE)
_DOCUMENT_WRAPPER_RE = re.compile(r"<(?:html|head|body)\b", re.IGNORECASE)


def _has_document_wrapper(content: str) -> bool:
    # html.parser preserves explicit wrappers without synthesizing them for
    # fragments. SVG titles, comments and script examples are not documents.
    if not _DOCUMENT_WRAPPER_RE.search(content):
        return False
    # The Python extractor can enclose a surviving body in a div. Ignore
    # foreign content, where document-like tags can belong to a chart.
    wrappers = BeautifulSoup(content, "html.parser").find_all(["html", "head", "body"])
    return any(wrapper.find_parent(["svg", "math"]) is None for wrapper in wrappers)


def _resolve_html_urls(html: str, url: str) -> str:
    """Resolve destinations before extraction can discard the document's base tag."""
    # A base element requires a literal start-tag prefix. False positives in
    # comments or text elements still go through HTML5 tree construction.
    base = BeautifulSoup(html, "html5lib").find("base", href=True) if _BASE_TAG_RE.search(html) else None
    base_url = url
    if base is not None:
        try:
            candidate = urljoin(url, str(base["href"]).strip())
            # Keep only bases urljoin can resolve relative paths against.
            # Opaque bases fall back to the fetched URL; hierarchical FTP remains valid.
            if urlparse(candidate).scheme in uses_relative:
                base_url = candidate
        except ValueError:
            pass  # An invalid base must not prevent extraction of the page.
    resolver = _DestinationRewriter(html, base_url)
    resolver.feed(html)
    resolver.close()
    return resolver.result()


# Tokenize attributes only inside a start tag identified by HTMLParser. Keeping
# source spans avoids rebuilding malformed markup before jsdom parses it.
_ATTRIBUTE_RE = re.compile(r"""([^\s/>=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]*))?""")
# Only semicolon-terminated references decode inside an attribute value.
# Text-mode unescape() also expands e.g. "&reg" in "?w=300&region=1",
# corrupting query strings that were already absolute.
_ATTRIBUTE_CHARREF_RE = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]+);")


def _unescape_attribute(value: str) -> str:
    return _ATTRIBUTE_CHARREF_RE.sub(lambda match: unescape(match.group(0)), value)


def _resolve_srcset(value: str, base_url: str) -> str:
    """Resolve every candidate URL in a ``srcset`` value against *base_url*.

    Candidates are comma-separated, but a URL itself may contain commas
    (``data:`` URLs do), so split the way the HTML parser does: a URL runs
    to the next whitespace, then descriptors run to the next comma. A value
    whose candidates are already absolute is returned unchanged.
    """
    candidates: list[str] = []
    changed = False
    pos, end = 0, len(value)
    while pos < end:
        while pos < end and value[pos] in " \t\n\r\f,":
            pos += 1
        if pos >= end:
            break
        start = pos
        while pos < end and value[pos] not in " \t\n\r\f":
            pos += 1
        url = value[start:pos]
        descriptors = ""
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            start = pos
            while pos < end and value[pos] != ",":
                pos += 1
            descriptors = value[start:pos].strip()
            pos += 1  # consume the separator comma, if any
        if not url:
            continue
        try:
            resolved = urljoin(base_url, url)
        except ValueError:
            resolved = url  # A malformed candidate must not block its siblings.
        changed = changed or resolved != url
        candidates.append(f"{resolved} {descriptors}" if descriptors else resolved)
    return ", ".join(candidates) if changed else value


class _DestinationRewriter(HTMLParser):
    # Treat link examples inside text-only elements as data, including nested
    # script-looking text; only the matching closing tag resumes tokenization.
    CDATA_CONTENT_ELEMENTS = ("script", "style", "textarea", "title", "xmp", "iframe", "noembed", "noframes", "plaintext")

    def __init__(self, html: str, base_url: str):
        super().__init__(convert_charrefs=False)
        self.html = html
        self.base_url = base_url
        self.text_element: str | None = None
        self.line_offsets = [0, *(match.end() for match in re.finditer("\n", html))]
        self.replacements: list[tuple[int, int, str]] = []

    def handle_starttag(self, tag, attrs):
        if self.text_element is not None:
            return
        if tag in {"textarea", "title", "xmp", "iframe", "noembed", "noframes", "plaintext"}:
            self.text_element = tag
            return
        attributes = {"a": {"href"}, "img": {"src", "srcset"}, "source": {"src", "srcset"}}.get(tag)
        if attributes is None:
            return
        raw = self.get_starttag_text()
        tag_end = re.match(r"<[^\s/>]+", raw).end()
        seen: set[str] = set()
        for match in _ATTRIBUTE_RE.finditer(raw, tag_end):
            attribute = match.group(1).lower()
            # Browsers use the first duplicate attribute, including a bare one.
            if attribute not in attributes or attribute in seen:
                continue
            seen.add(attribute)
            value = match.group(2)
            if value is not None:
                raw_value = value[1:-1] if value.startswith(('"', "'")) else value
                original = _unescape_attribute(raw_value)
                try:
                    if attribute == "srcset":
                        resolved = _resolve_srcset(original, self.base_url)
                    else:
                        resolved = urljoin(self.base_url, original.strip())
                except ValueError:
                    continue
                if resolved != original:
                    line, column = self.getpos()
                    offset = self.line_offsets[line - 1] + column
                    replacement = '"' + escape(resolved, quote=True) + '"'
                    self.replacements.append(
                        (offset + match.start(2), offset + match.end(2), replacement)
                    )
            elif attribute != "srcset":
                line, column = self.getpos()
                offset = self.line_offsets[line - 1] + column + match.end(1)
                replacement = '="' + escape(self.base_url, quote=True) + '"'
                self.replacements.append((offset, offset, replacement))

    def handle_endtag(self, tag):
        if tag == self.text_element and tag != "plaintext":
            self.text_element = None

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def result(self) -> str:
        parts = []
        cursor = 0
        for start, end, value in self.replacements:
            parts.extend((self.html[cursor:start], value))
            cursor = end
        parts.append(self.html[cursor:])
        return "".join(parts)


class ReadabilityExtractor:
    def extract_article(self, html: str, *, url: str | None = None) -> Article:
        global _readability_js_launch_failed

        if url:
            html = _resolve_html_urls(html, url)
        article = None
        if _readability_js_available():
            try:
                article = simple_json_from_html_string(html, use_readability=True)
            except (subprocess.CalledProcessError, FileNotFoundError) as exc:
                # A missing executable is an environment-level failure. A
                # non-zero exit can be document-specific (OOM, stack depth,
                # malformed input), so only disable Node for the former.
                if isinstance(exc, FileNotFoundError):
                    _readability_js_launch_failed = True
                stderr = getattr(exc, "stderr", None)
                if isinstance(stderr, bytes):
                    stderr = stderr.decode(errors="replace")
                stderr_info = f"; stderr={stderr.strip()}" if isinstance(stderr, str) and stderr.strip() else ""
                logger.warning(
                    "Readability.js extraction failed with %s%s; falling back to pure-Python extraction",
                    type(exc).__name__,
                    stderr_info,
                    exc_info=True,
                )
        if article is None:
            try:
                article = simple_json_from_html_string(html, use_readability=False)
            except IndexError:
                # readabilipy + bs4>=4.13 can raise IndexError when stripping empty SPA shells leaves an empty tree.
                article = {}

        html_content = article.get("content")
        if not html_content or not str(html_content).strip():
            html_content = "No content could be extracted from this page"

        # A whole-document result needs the source body to retain link markup.
        # Parse it as HTML so body-like text in the head cannot select the start.
        if html and _has_document_wrapper(html_content):
            logger.info("Readability extraction returned the unextracted document; using HTML body")
            body = BeautifulSoup(html, "html5lib").body
            html_content = body.decode_contents() if body is not None else html

        title = article.get("title")
        if not title or not str(title).strip():
            title = "Untitled"

        return Article(title=title, html_content=html_content, url=url)
