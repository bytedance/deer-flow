import asyncio
import json
import logging
from typing import Any, Self

import httpx

logger = logging.getLogger(__name__)


class Crawl4AiHTTPFailure(str):
    """Carry the server's HTTP status while keeping the client result string-compatible."""

    status_code: int

    @classmethod
    def from_response(cls, response: httpx.Response) -> Self:
        result = cls(f"Error: Crawl4AI HTTP {response.status_code}: {response.text[:200]}")
        result.status_code = response.status_code
        return result


class Crawl4AiClient:
    """Client for a self-hosted Crawl4AI Docker server (POST /md)."""

    def __init__(self, base_url: str, token: str = "", timeout_s: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout_s = timeout_s

    async def fetch_markdown(self, url: str, filter_mode: str = "fit") -> str:
        """Fetch a page's clean markdown via Crawl4AI's POST /md endpoint.

        Args:
            url: The URL to fetch.
            filter_mode: Crawl4AI markdown filter ("fit", "raw", "bm25", "llm").

        Returns:
            Markdown content, or an "Error: ..." string on failure.
        """
        payload: dict[str, Any] = {"url": url, "f": filter_mode}
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        logger.debug(f"Fetching URL via Crawl4AI: {url}")
        try:
            # Client construction loads TLS trust synchronously; keep it off the loop.
            async with await asyncio.to_thread(httpx.AsyncClient, timeout=self.timeout_s) as client:
                resp = await client.post(f"{self.base_url}/md", json=payload, headers=headers)

                if resp.status_code != 200:
                    return Crawl4AiHTTPFailure.from_response(resp)

                try:
                    data = resp.json()
                except (json.JSONDecodeError, ValueError):
                    content_type = resp.headers.get("content-type", "unknown")
                    return f"Error: Crawl4AI returned a non-JSON 200 response (content-type: {content_type}): {resp.text[:200]}"

                # A JSON 200 that is not an object is a format error, not a
                # success: indexing it raised "'list' object has no attribute
                # 'get'" and the generic handler below echoed that Python text
                # to the agent. Sibling providers (tavily's _response_objects)
                # report a format error instead.
                if not isinstance(data, dict):
                    logger.error("Crawl4AI returned an unexpected payload type: %s", type(data).__name__)
                    return "Error: Crawl4AI returned an unexpected response format"

                if not data.get("success", False):
                    return f"Error: Crawl4AI reported failure for {url}"

                markdown = data.get("markdown") or ""
                if not isinstance(markdown, str):
                    logger.error("Crawl4AI returned an unexpected 'markdown' payload type: %s", type(markdown).__name__)
                    return "Error: Crawl4AI returned an unexpected response format"
                if not markdown.strip():
                    return "Error: Crawl4AI returned empty markdown"

                return markdown

        except httpx.TimeoutException:
            return f"Error: Crawl4AI request timed out after {self.timeout_s}s"
        except httpx.RequestError as e:
            logger.error(f"Crawl4AI request failed: {e}")
            return f"Error: Crawl4AI request failed: {e!s}"
        except Exception as e:
            logger.error(f"Crawl4AI fetch failed: {e}")
            return f"Error: Crawl4AI fetch failed: {e!s}"
