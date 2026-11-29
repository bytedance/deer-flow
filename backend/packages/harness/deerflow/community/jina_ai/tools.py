import asyncio
import logging

from langchain.tools import tool

from deerflow.community.fetch_signals import FetchEscalationSignals, analyze_html_for_escalation, format_escalation_note
from deerflow.community.jina_ai.jina_client import JinaClient, JinaHTTPFailure
from deerflow.community.url_safety import validate_hosted_fetch_url
from deerflow.config import get_app_config
from deerflow.utils.readability import ReadabilityExtractor

logger = logging.getLogger(__name__)
readability_extractor = ReadabilityExtractor()

DEFAULT_MAX_CHARS = 4096


def _coerce_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _coerce_timeout(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _coerce_proxy(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    proxy = value.strip()
    return proxy or None


def _coerce_max_chars(value: object) -> int:
    """Coerce the ``max_chars`` output cap; anything but a positive integer keeps the default."""
    if value is None:
        return DEFAULT_MAX_CHARS

    max_chars = value
    if isinstance(value, str) and (digits := value.strip()).isascii() and digits.isdecimal():
        try:
            max_chars = int(digits)
        except ValueError:
            max_chars = None
    if isinstance(max_chars, int) and not isinstance(max_chars, bool) and max_chars > 0:
        return max_chars

    logger.warning("Jina web_fetch: invalid max_chars %r in config; using %s", value, DEFAULT_MAX_CHARS)
    return DEFAULT_MAX_CHARS


def _truncate_markdown(markdown: str, max_chars: int) -> str:
    """Cut to ``max_chars`` and append a truncation note so the model knows more text exists."""
    if len(markdown) <= max_chars:
        return markdown
    return f"{markdown[:max_chars]}\n\n[web_fetch: truncated to the first {max_chars} of {len(markdown)} characters]"


def _extract_and_analyze(html_content: str, url: str, max_chars: int) -> tuple[str, FetchEscalationSignals]:
    article = readability_extractor.extract_article(html_content, url=url)
    markdown = article.to_markdown()
    signals = analyze_html_for_escalation(html_content, markdown, max_chars=max_chars)
    output = _truncate_markdown(markdown, max_chars) + format_escalation_note(signals)
    return output, signals


@tool("web_fetch", parse_docstring=True, response_format="content_and_artifact")
async def web_fetch_tool(url: str) -> tuple[str, dict | None]:
    """Fetch the contents of a web page at a given URL.
    Only fetch EXACT URLs that have been provided directly by the user or have been returned in results from the web_search and web_fetch tools.
    This tool can NOT access content that requires authentication, such as private Google Docs or pages behind login walls.
    Do NOT add www. to URLs that do NOT have them.
    URLs must include the schema: https://example.com is a valid URL while example.com is an invalid URL.

    Args:
        url: The URL to fetch the contents of.
    """
    url_error = validate_hosted_fetch_url(url)
    if url_error:
        return url_error, None

    jina_client = JinaClient()
    timeout = 10
    proxy = None
    trust_env = True
    max_chars = DEFAULT_MAX_CHARS
    request_options = {}
    # Config resolution stats and hashes the config files; keep it off the event loop.
    config = (await asyncio.to_thread(get_app_config)).get_tool_config("web_fetch")
    if config is not None:
        timeout = _coerce_timeout(config.model_extra.get("timeout"), timeout)
        proxy = _coerce_proxy(config.model_extra.get("proxy"))
        trust_env = _coerce_bool(config.model_extra.get("trust_env"), trust_env)
        max_chars = _coerce_max_chars(config.model_extra.get("max_chars"))
        request_options = {key: config.model_extra[key] for key in ("max_retries", "retry_budget_seconds", "max_response_bytes", "request_admission") if key in config.model_extra}
    html_content = await jina_client.crawl(url, return_format="html", timeout=timeout, proxy=proxy, trust_env=trust_env, **request_options)
    if isinstance(html_content, JinaHTTPFailure):
        content = str(html_content)
        if html_content.status_code == 401:
            content += "\n\nCheck JINA_API_KEY before retrying Jina Reader. Use another available source or report the fetch limitation."
        return content, {"deerflow_http_response": {"status_code": html_content.status_code}}
    if html_content.startswith("Error:"):
        return html_content, None
    output, signals = await asyncio.to_thread(_extract_and_analyze, html_content, url, max_chars)
    artifact = {"deerflow_fetch_signals": signals.to_artifact()} if (signals.should_escalate or signals.truncated) else None
    return output, artifact
