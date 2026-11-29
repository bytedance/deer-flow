"""Zero-cost deterministic HTML signal detector for Tier 1 web_fetch escalation.

Inspects raw HTML already downloaded by a static web_fetch provider alongside
its extracted Markdown text to surface structured signals (JS-only shells,
interactive charts/canvases, substantive embedded iframes, and truncation)
without launching any browser or making extra network requests.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

DEFAULT_MAX_CHARS = 4096

# Known analytics, advertising, consent, and challenge iframe hosts ignored so
# ordinary static articles do not emit false-positive escalation hints.
_NOISE_IFRAME_HOST_SUFFIXES = (
    "googletagmanager.com",
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "adnxs.com",
    "amazon-adsystem.com",
    "facebook.com",
    "connect.facebook.net",
    "cookiebot.com",
    "onetrust.com",
    "trustarc.com",
    "recaptcha.net",
    "hcaptcha.com",
    "challenges.cloudflare.com",
    "intercom.io",
    "hotjar.com",
    "segment.io",
)

# Concrete DOM attribute / script-URL tokens associated with interactive data
# visualization widgets rather than ordinary prose.
_CHART_SCRIPT_URL_TOKENS = (
    "echarts",
    "plotly",
    "highcharts",
    "tableau",
    "tradingview",
    "powerbi",
    "vega-embed",
    "chart.js",
    "chart.min.js",
    "owid-grapher",
    "grapher.js",
    "grapher.mjs",
    "observablehq",
)

_CHART_ATTR_TOKENS = (
    "data-grapher-src",
    "owid-grapher",
    "grapher-component",
    "plotly-graph-div",
    "highcharts-container",
    "tableauplaceholder",
    "tradingview-widget",
    "vega-embed",
)

_JS_REQUIRED_PHRASES = (
    "enable javascript",
    "javascript is required",
    "requires javascript",
    "please turn on javascript",
    "browser does not support javascript",
)

_SPA_ROOT_IDS = frozenset({"root", "app", "__next", "__nuxt", "svelte"})
_DATA_SCRIPT_TYPES = frozenset({"application/ld+json", "application/json", "importmap", "speculationrules"})
_PX_RE = re.compile(r"^\s*(\d+)(?:px)?\s*$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class FetchEscalationSignals:
    """Structured escalation signals extracted from a Tier 1 HTML fetch."""

    reasons: tuple[str, ...]
    truncated: bool
    total_chars: int
    retained_chars: int
    substantive_iframe_count: int
    noise_iframe_count: int
    canvas_count: int
    chart_markers: tuple[str, ...]

    @property
    def should_escalate(self) -> bool:
        """True when dynamic/interactive HTML signals indicate static fetch may be incomplete."""
        return bool(self.reasons)

    def to_artifact(self) -> dict[str, object]:
        """Serialize as compact, untrusted-data-free metadata for ToolMessage.artifact."""
        return {
            "should_escalate": self.should_escalate,
            "reasons": list(self.reasons),
            "truncated": self.truncated,
            "total_chars": self.total_chars,
            "retained_chars": self.retained_chars,
            "substantive_iframe_count": self.substantive_iframe_count,
            "noise_iframe_count": self.noise_iframe_count,
            "canvas_count": self.canvas_count,
            "chart_markers": list(self.chart_markers),
        }


def coerce_max_chars(
    value: object,
    *,
    provider_name: str = "web_fetch",
    log: logging.Logger | None = None,
) -> int:
    """Coerce the ``max_chars`` output cap; anything but a positive integer keeps the default."""
    if value is None:
        return DEFAULT_MAX_CHARS

    max_chars = value
    if isinstance(value, str) and (digits := value.strip()).isdecimal():
        try:
            max_chars = int(digits)
        except ValueError:
            max_chars = None  # Python can reject an integer string that exceeds its digit limit.
    if isinstance(max_chars, int) and not isinstance(max_chars, bool) and max_chars > 0:
        return max_chars

    (log or logger).warning("%s web_fetch: invalid max_chars %r in config; using %s", provider_name, value, DEFAULT_MAX_CHARS)
    return DEFAULT_MAX_CHARS


def truncate_markdown(markdown: str, max_chars: int) -> str:
    """Cut to ``max_chars`` and say so, so the model knows the page goes on."""
    if len(markdown) <= max_chars:
        return markdown
    return f"{markdown[:max_chars]}\n\n[web_fetch: truncated to the first {max_chars} of {len(markdown)} characters]"


def _host_matches_suffix(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith(f".{suffix}")


def _safe_hostname(url: str) -> str:
    """Extract a lowercase hostname without aborting on malformed URLs."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _is_noise_host(host: str) -> bool:
    return bool(host) and any(_host_matches_suffix(host, suffix) for suffix in _NOISE_IFRAME_HOST_SUFFIXES)


def _parse_px(raw: str | None) -> int | None:
    if not raw:
        return None
    match = _PX_RE.match(raw)
    return int(match.group(1)) if match else None


class _HTMLSignalParser(HTMLParser):
    """Single-pass linear HTML inspector for scripts, iframes, canvases, and SPA shells."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_executable_script = False
        self._in_noscript = False
        self.script_bytes = 0
        self.external_script_count = 0
        self.canvas_count = 0
        self.substantive_iframe_count = 0
        self.noise_iframe_count = 0
        self.spa_roots: set[str] = set()
        self.chart_markers: set[str] = set()
        self.noscript_js_warning = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag_l == "noscript":
            self._in_noscript = True
            return

        if tag_l == "script":
            script_type = attr_map.get("type", "").strip().lower().split(";", 1)[0]
            self._in_executable_script = script_type not in _DATA_SCRIPT_TYPES
            src = attr_map.get("src", "").strip()
            if src and self._in_executable_script:
                src_lower = src.lower()
                if not _is_noise_host(_safe_hostname(src)):
                    self.external_script_count += 1
                for token in _CHART_SCRIPT_URL_TOKENS:
                    if token in src_lower:
                        self.chart_markers.add(token)
            return

        if self._in_noscript:
            return

        if tag_l == "canvas":
            self.canvas_count += 1
            return

        if tag_l == "iframe":
            self._classify_iframe(attr_map)
            return

        elem_id = attr_map.get("id", "").strip().lower()
        if elem_id in _SPA_ROOT_IDS:
            self.spa_roots.add(elem_id)

        for key, value in attr_map.items():
            if key in {"id", "class"} or key.startswith("data-"):
                candidate = f"{key}={value}".lower()
                for token in _CHART_ATTR_TOKENS:
                    if token in candidate:
                        self.chart_markers.add(token)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "script":
            self._in_executable_script = False
        elif tag_l == "noscript":
            self._in_noscript = False

    def handle_data(self, data: str) -> None:
        if self._in_executable_script:
            self.script_bytes += len(data)
        elif self._in_noscript and not self.noscript_js_warning:
            low = data.lower()
            if any(phrase in low for phrase in _JS_REQUIRED_PHRASES):
                self.noscript_js_warning = True

    def _classify_iframe(self, attr_map: dict[str, str]) -> None:
        if "hidden" in attr_map or attr_map.get("aria-hidden", "").strip().lower() == "true":
            self.noise_iframe_count += 1
            return

        style = attr_map.get("style", "").replace(" ", "").lower()
        if "display:none" in style or "visibility:hidden" in style:
            self.noise_iframe_count += 1
            return

        width = _parse_px(attr_map.get("width"))
        height = _parse_px(attr_map.get("height"))
        if (width is not None and width <= 2) or (height is not None and height <= 2):
            self.noise_iframe_count += 1
            return

        src = attr_map.get("src", "").strip()
        srcdoc = attr_map.get("srcdoc", "").strip()
        if not src and not srcdoc:
            self.noise_iframe_count += 1
            return
        if src.lower().startswith(("about:", "javascript:")):
            self.noise_iframe_count += 1
            return

        host = _safe_hostname(src)
        if _is_noise_host(host):
            self.noise_iframe_count += 1
            return

        self.substantive_iframe_count += 1


def analyze_html_for_escalation(
    html_content: str,
    extracted_markdown: str,
    *,
    max_chars: int,
) -> FetchEscalationSignals:
    """Analyze fetched HTML and extracted Markdown for dynamic/interactive blind spots."""
    parser = _HTMLSignalParser()
    parser.feed(html_content)
    parser.close()

    total_chars = len(extracted_markdown)
    retained_chars = min(total_chars, max_chars)
    truncated = total_chars > max_chars
    low_markdown = extracted_markdown.lower()

    reasons: list[str] = []

    # Require short extracted text for JS-shell prose phrases so long static
    # tutorials discussing JavaScript do not false-positive.
    if total_chars < 1200 and (parser.noscript_js_warning or any(phrase in low_markdown for phrase in _JS_REQUIRED_PHRASES)):
        reasons.append("js_required_shell")
    elif parser.spa_roots and total_chars < 800 and (parser.script_bytes > 15_000 or parser.external_script_count > 0):
        reasons.append("spa_empty_root")
    elif total_chars < 250 and parser.script_bytes > 30_000:
        reasons.append("low_text_heavy_script")

    if parser.canvas_count > 0 or parser.chart_markers:
        reasons.append("interactive_chart_or_canvas")

    if parser.substantive_iframe_count > 0:
        reasons.append("embedded_iframes")

    return FetchEscalationSignals(
        reasons=tuple(reasons),
        truncated=truncated,
        total_chars=total_chars,
        retained_chars=retained_chars,
        substantive_iframe_count=parser.substantive_iframe_count,
        noise_iframe_count=parser.noise_iframe_count,
        canvas_count=parser.canvas_count,
        chart_markers=tuple(sorted(parser.chart_markers)),
    )


def format_escalation_note(signals: FetchEscalationSignals) -> str:
    """Render a concise model-facing escalation note without echoing untrusted page strings."""
    if not signals.should_escalate:
        return ""
    reasons = ", ".join(signals.reasons)
    return (
        f"\n\n[web_fetch: dynamic page signals detected ({reasons}); static extraction may omit "
        "JS-rendered data, charts, embedded frames, or interactive controls — escalate to an "
        "interactive browser or computer-use tool if those elements are needed]"
    )
