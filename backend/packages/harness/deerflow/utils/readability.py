import logging
import os
import re
import shutil
import subprocess
from html import escape, unescape
from html.parser import HTMLParser
from pathlib import Path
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
_readability_bootstrap_attempted = False


def _readabilipy_js_dir() -> Path:
    import readabilipy

    return Path(readabilipy.__file__).parent / "javascript"


_NPM_INSTALL_TIMEOUT_SECONDS = 120
_NPM_KILL_DRAIN_TIMEOUT_SECONDS = 5


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """Kill the npm install's wrapper and descendants, then reap it.

    TerminateProcess on the npm.cmd wrapper can leave a surviving node.exe
    holding the stderr pipe open; the tree kill plus bounded reap mirror
    LocalSandbox's Windows command cleanup.
    """
    try:
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("Failed to taskkill the npm install process tree", exc_info=True)
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            logger.debug("npm install process %s exited before the fallback kill", process.pid)
    try:
        process.wait(timeout=10)
    except subprocess.SubprocessError:
        logger.warning("npm install process tree for pid %s did not exit after taskkill", process.pid)


def _bootstrap_readability_js() -> None:
    """Install readabilipy's node_modules on Windows when its own probe cannot.

    readabilipy invokes npm as ``["npm", ...]``, which raises FileNotFoundError
    on Windows because npm ships as ``npm.cmd`` and CreateProcess ignores
    PATHEXT. Its node probe therefore always fails there and every extraction
    silently degrades to the pure-Python path. Resolve npm through
    ``shutil.which`` (PATHEXT-aware) and run ``npm install`` once, mirroring
    ``readabilipy.utils.run_npm_install``. Any failure keeps that fallback.

    Like readabilipy's own POSIX path, the installed dependency versions are
    unpinned: readabilipy's wheel ships only a ``package.json`` with loose
    ranges and no lockfile, so the tree is resolved from latest-matching
    releases at install time and is not reproducible across hosts.
    """
    global _readability_bootstrap_attempted

    if _readability_bootstrap_attempted or os.name != "nt":
        return
    _readability_bootstrap_attempted = True

    jsdir = _readabilipy_js_dir()
    if not (jsdir / "package.json").is_file() or (jsdir / "node_modules").is_dir():
        return
    npm = shutil.which("npm")
    if npm is None:
        logger.warning("npm is not on PATH; Readability.js stays unavailable on this Windows host")
        return
    logger.info("Installing Readability.js node dependencies via %s (one-time, may take a while)...", npm)
    try:
        with subprocess.Popen([npm, "install"], cwd=jsdir, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
            try:
                _, stderr = process.communicate(timeout=_NPM_INSTALL_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                # Killing the npm.cmd wrapper leaves any surviving node.exe
                # grandchild holding the stderr pipe open, so the post-kill
                # drain needs its own deadline too.
                _terminate_process_tree(process)
                try:
                    _, stderr = process.communicate(timeout=_NPM_KILL_DRAIN_TIMEOUT_SECONDS)
                except subprocess.SubprocessError:
                    logger.warning("npm install output could not be collected after the timeout")
                    stderr = b""
                logger.warning(
                    "npm install for Readability.js timed out after %ss; using the Python fallback",
                    _NPM_INSTALL_TIMEOUT_SECONDS,
                )
                return
    except (subprocess.SubprocessError, OSError):
        logger.warning("npm install for Readability.js failed; using the Python fallback", exc_info=True)
        return
    if process.returncode != 0:
        stderr = stderr.decode(errors="replace").strip() if stderr else ""
        logger.warning("npm install for Readability.js exited with %s%s; using the Python fallback", process.returncode, f": {stderr}" if stderr else "")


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
            _bootstrap_readability_js()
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
        attribute = {"a": "href", "img": "src"}.get(tag)
        if attribute is None:
            return
        raw = self.get_starttag_text()
        tag_end = re.match(r"<[^\s/>]+", raw).end()
        for match in _ATTRIBUTE_RE.finditer(raw, tag_end):
            if match.group(1).lower() != attribute:
                continue
            value = match.group(2)
            if value is not None:
                original = unescape(value[1:-1] if value.startswith(('"', "'")) else value)
                try:
                    resolved = urljoin(self.base_url, original.strip())
                except ValueError:
                    return
                if resolved != original:
                    line, column = self.getpos()
                    offset = self.line_offsets[line - 1] + column
                    self.replacements.append((offset + match.start(2), offset + match.end(2), '"' + escape(resolved, quote=True) + '"'))
            else:
                line, column = self.getpos()
                offset = self.line_offsets[line - 1] + column + match.end(1)
                self.replacements.append((offset, offset, '="' + escape(self.base_url, quote=True) + '"'))
            # Browsers use the first duplicate attribute, including a bare one.
            return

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
