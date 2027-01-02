import asyncio
import logging
import os
import shutil
from contextlib import suppress

import httpx
from langchain.tools import tool

from deerflow.community.fetch_signals import DEFAULT_MAX_CHARS, coerce_max_chars, truncate_markdown
from deerflow.community.url_safety import validate_delegated_backend_url, validate_public_http_url
from deerflow.config import get_app_config

logger = logging.getLogger(__name__)


def _coerce_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def _coerce_timeout(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str):
        try:
            parsed = int(value)
            return parsed if parsed > 0 else default
        except ValueError:
            return default
    return default


def _resolve_server_url(config_extra: dict) -> str | None:
    raw = config_extra.get("server_url") or os.getenv("BLOOD_BROWSER_URL")
    if isinstance(raw, str) and raw.strip():
        return raw.strip().rstrip("/")
    return None


def _resolve_executable(config_extra: dict) -> str | None:
    raw = config_extra.get("blood_path") or os.getenv("BLOOD_BROWSER_PATH") or shutil.which("blood-browser")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


@tool("web_fetch", parse_docstring=True)
async def web_fetch_tool(url: str) -> str:
    """Fetch and render the contents of a web page at a given URL using Blood Browser.
    Only fetch EXACT URLs that have been provided directly by the user or returned in search results.
    URLs must include the schema: https://example.com is valid while example.com is invalid.

    Args:
        url: The URL to fetch and render as Markdown.
    """
    config = (await asyncio.to_thread(get_app_config)).get_tool_config("web_fetch")
    extra = getattr(config, "model_extra", None) or {}
    allow_private_addresses = _coerce_bool(extra.get("allow_private_addresses"), False)
    network_isolation_confirmed = _coerce_bool(extra.get("network_isolation_confirmed"), False)

    url_error = await asyncio.to_thread(
        validate_public_http_url,
        url,
        allow_private_addresses=allow_private_addresses,
    )
    if url_error:
        return url_error

    timeout = _coerce_timeout(extra.get("timeout"), 30)
    max_chars = coerce_max_chars(extra.get("max_chars", DEFAULT_MAX_CHARS), provider_name="Blood Browser", log=logger)
    server_url = _resolve_server_url(extra)

    if server_url:
        backend_error = await asyncio.to_thread(
            validate_delegated_backend_url,
            server_url,
            network_isolation_confirmed=network_isolation_confirmed,
        )
        if backend_error:
            return backend_error

        client = await asyncio.to_thread(httpx.AsyncClient, timeout=float(timeout))
        try:
            response = await client.post(
                f"{server_url}/v1/markdown",
                json={"url": url},
            )
            response.raise_for_status()
            return truncate_markdown(response.text, max_chars)
        except httpx.HTTPStatusError as exc:
            logger.warning("Blood Browser HTTP error (status=%s)", exc.response.status_code)
            return f"Error: Blood Browser returned HTTP {exc.response.status_code}."
        except Exception as exc:
            logger.warning("Blood Browser request failed (%s)", type(exc).__name__)
            return f"Error: Blood Browser request failed ({type(exc).__name__})."
        finally:
            await client.aclose()

    if not network_isolation_confirmed:
        return (
            "Error: Refusing local Blood Browser CLI rendering without `network_isolation_confirmed=True` "
            "in tool config. Confirm the renderer's outbound network is isolated from private and metadata "
            "networks, or configure an isolated `server_url`."
        )

    executable = _resolve_executable(extra)
    if not executable:
        return "Error: Blood Browser executable not found. Install it from https://github.com/context-dot-dev/blood-browser, set `BLOOD_BROWSER_PATH`, or configure `server_url` / `BLOOD_BROWSER_URL`."

    try:
        proc = await asyncio.create_subprocess_exec(
            executable,
            "markdown",
            url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        logger.warning("Blood Browser CLI failed to launch (%s)", type(exc).__name__)
        return f"Error: Failed to start Blood Browser executable ({type(exc).__name__})."

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=float(timeout))
    except TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        logger.warning("Blood Browser CLI timed out after %ss", timeout)
        return f"Error: Blood Browser timed out after {timeout}s."
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            getattr(proc, "terminate", proc.kill)()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        raise

    if proc.returncode != 0:
        logger.warning("Blood Browser CLI exited with code %s", proc.returncode)
        return f"Error: Blood Browser exited with status {proc.returncode}."

    return truncate_markdown(stdout_bytes.decode("utf-8", errors="replace"), max_chars)
