"""Remote Cua desktop backend talking JSON-RPC over HTTP to an external cua-spacesd.

Protocol trap:
- ``DELETE /mcp`` tears down the upstream driver session only when ``x-cua-agent-session``
  is present and ``mcp-session-id`` is OMITTED. Sending both headers together is a no-op in
  ``cua-spacesd`` and would leak the remote desktop session.
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import json
import logging
import posixpath
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

from deerflow.community.cua.driver_calls import (
    MAX_FRAME_BYTES,
    REQUIRED_DRIVER_TOOLS,
    CuaDriverBackend,
    DriverCallResult,
)
from deerflow.computer.backend import BackendCapabilities, Frame
from deerflow.computer.errors import ComputerError, ComputerErrorCode

logger = logging.getLogger(__name__)

_MAX_BODY_BYTES = 32 * 1024 * 1024
_MAX_FRAME_B64_CHARS = ((MAX_FRAME_BYTES + 2) // 3) * 4
_HANDSHAKE_OPTIONAL_STATUSES = frozenset({400, 404, 405})
_MAX_TOOLS_LIST_PAGES = 32


def normalize_remote_target_id(base_url: str) -> str:
    """Canonicalize a remote runtime base URL into a stable capacity target identifier."""
    cleaned = base_url.strip()
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    hostname = parsed.hostname.lower() if parsed.hostname else ""
    if not scheme or not hostname:
        return cleaned.rstrip("/")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    host_part = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{host_part}:{port}" if port is not None else host_part
    raw_path = parsed.path
    if not raw_path or raw_path == "/":
        path = ""
    else:
        norm_path = posixpath.normpath(raw_path).rstrip("/")
        path = "" if norm_path in {"", "/", "."} else norm_path
    return f"{scheme}://{netloc}{path}"


class _RemoteHttpStatusError(Exception):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"HTTP {status_code}")


def _parse_sse_event_lines(data_lines: list[str], request_id: int) -> dict[str, Any] | None:
    if not data_lines:
        return None
    payload_text = "\n".join(data_lines)
    try:
        parsed = json.loads(payload_text)
    except ValueError:
        return None
    if isinstance(parsed, dict) and parsed.get("id") == request_id and ("result" in parsed or "error" in parsed):
        return parsed
    return None


async def _read_bounded_body(response: httpx.Response) -> bytes:
    content_length = response.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > _MAX_BODY_BYTES:
                raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
        except ValueError:
            pass

    chunks = bytearray()
    total_bytes = 0
    async for chunk in response.aiter_bytes():
        total_bytes += len(chunk)
        if total_bytes > _MAX_BODY_BYTES:
            raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
        chunks.extend(chunk)
    return bytes(chunks)


async def _read_sse_rpc_response(response: httpx.Response, request_id: int) -> dict[str, Any] | None:
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending = ""
    data_lines: list[str] = []
    total_bytes = 0

    async for chunk in response.aiter_bytes():
        total_bytes += len(chunk)
        if total_bytes > _MAX_BODY_BYTES:
            raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
        if not chunk:
            continue
        pending += decoder.decode(chunk, final=False)
        if pending.endswith("\r"):
            ready, pending = pending[:-1], "\r"
        else:
            ready, pending = pending, ""
        ready = ready.replace("\r\n", "\n").replace("\r", "\n")
        parts = ready.split("\n")
        pending = parts[-1] + pending
        for line in parts[:-1]:
            if line == "":
                parsed = _parse_sse_event_lines(data_lines, request_id)
                data_lines.clear()
                if parsed is not None:
                    return parsed
            elif line.startswith("data:"):
                value = line[5:]
                if value.startswith(" "):
                    value = value[1:]
                data_lines.append(value)

    pending += decoder.decode(b"", final=True)
    if pending:
        pending = pending.replace("\r\n", "\n").replace("\r", "\n")
        for line in pending.split("\n"):
            if line == "":
                parsed = _parse_sse_event_lines(data_lines, request_id)
                data_lines.clear()
                if parsed is not None:
                    return parsed
            elif line.startswith("data:"):
                value = line[5:]
                if value.startswith(" "):
                    value = value[1:]
                data_lines.append(value)
    return _parse_sse_event_lines(data_lines, request_id)


class CuaRemoteBackend(CuaDriverBackend):
    """HTTP/JSON-RPC client for an operator-supplied remote Cua runtime."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str | None,
        timeout_seconds: float,
        session_label: str,
        transport: httpx.AsyncBaseTransport | None = None,
        stream_max_image_dimension: int = 1280,
        stream_enabled: bool = True,
    ) -> None:
        super().__init__(stream_max_image_dimension=stream_max_image_dimension)
        self._base_url = base_url.rstrip("/")
        self._target_id = normalize_remote_target_id(self._base_url)
        self._token = token
        self._timeout_seconds = timeout_seconds
        self._agent_label = session_label
        self._viewer_label = f"{session_label}-v"
        self._transport = transport
        self._stream_enabled = stream_enabled
        self._capabilities = BackendCapabilities(human_input=True, stream=False)
        self._client: httpx.AsyncClient | None = None
        self._rpc_id: int = 0
        self._mcp_sessions: dict[str, str] = {}
        self._used_labels: list[str] = []
        self._handshaked_labels: set[str] = set()
        self._handshake_locks: dict[str, asyncio.Lock] = {}

    @property
    def name(self) -> str:
        return "remote_cua"

    @property
    def target_id(self) -> str:
        return self._target_id

    @property
    def capabilities(self) -> BackendCapabilities:
        return self._capabilities

    def _build_client(self) -> httpx.AsyncClient:
        headers = {"authorization": f"Bearer {self._token}"} if self._token else {}
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(self._timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            transport=self._transport,
            headers=headers,
        )

    def _record_label(self, label: str) -> None:
        if label not in self._used_labels:
            self._used_labels.append(label)

    async def _rpc_raw(
        self,
        label: str,
        method: str,
        params: dict[str, Any] | None,
        *,
        notification: bool = False,
    ) -> Any:
        client = self._client
        if client is None:
            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)

        self._record_label(label)
        headers: dict[str, str] = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "x-cua-agent-session": label,
        }
        mcp_session_id = self._mcp_sessions.get(label)
        if mcp_session_id:
            headers["mcp-session-id"] = mcp_session_id

        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        req_id: int | None = None
        if not notification:
            self._rpc_id += 1
            req_id = self._rpc_id
            body["id"] = req_id
        if params is not None:
            body["params"] = params

        try:
            async with asyncio.timeout(self._timeout_seconds):
                async with client.stream("POST", "/mcp", json=body, headers=headers) as response:
                    returned_sid = response.headers.get("mcp-session-id")
                    if returned_sid:
                        self._mcp_sessions[label] = returned_sid

                    if not (200 <= response.status_code < 300):
                        logger.warning("Remote Cua POST /mcp returned HTTP %d", response.status_code)
                        raise _RemoteHttpStatusError(response.status_code)

                    if notification:
                        return None

                    content_type = response.headers.get("content-type", "").lower()
                    if content_type.startswith("text/event-stream"):
                        assert req_id is not None
                        payload = await _read_sse_rpc_response(response, req_id)
                        if payload is None:
                            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)
                    else:
                        raw_body = await _read_bounded_body(response)
                        try:
                            payload = json.loads(raw_body)
                        except (ValueError, UnicodeDecodeError):
                            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None
                        if not isinstance(payload, dict):
                            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)
                        if "id" in payload and payload.get("id") != req_id:
                            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)
        except (httpx.HTTPError, RuntimeError, TimeoutError) as exc:
            logger.warning("Remote Cua POST /mcp failed: %s", type(exc).__name__)
            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None

        if "error" in payload and payload["error"] is not None:
            raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
        if "result" not in payload:
            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)
        return payload["result"]

    async def _rpc(
        self,
        label: str,
        method: str,
        params: dict[str, Any] | None,
        *,
        notification: bool = False,
    ) -> Any:
        try:
            return await self._rpc_raw(label, method, params, notification=notification)
        except _RemoteHttpStatusError:
            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None

    async def _ensure_handshaked(self, label: str) -> None:
        if label in self._handshaked_labels:
            return
        lock = self._handshake_locks.setdefault(label, asyncio.Lock())
        async with lock:
            if label in self._handshaked_labels:
                return
            await self._handshake(label)

    async def _handshake(self, label: str) -> None:
        try:
            await self._rpc_raw(
                label,
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "deerflow", "version": "1"},
                },
            )
        except _RemoteHttpStatusError as exc:
            if exc.status_code in _HANDSHAKE_OPTIONAL_STATUSES:
                self._handshaked_labels.add(label)
                return
            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None
        except ComputerError as exc:
            if exc.code is ComputerErrorCode.BACKEND_ERROR:
                self._handshaked_labels.add(label)
                return
            raise

        try:
            await self._rpc_raw(label, "notifications/initialized", None, notification=True)
        except _RemoteHttpStatusError as exc:
            if exc.status_code not in _HANDSHAKE_OPTIONAL_STATUSES:
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None
        self._handshaked_labels.add(label)

    async def _list_all_tool_names(self) -> set[str]:
        tool_names: set[str] = set()
        cursor: str | None = None
        seen_cursors: set[str] = set()
        try:
            async with asyncio.timeout(self._timeout_seconds):
                for _ in range(_MAX_TOOLS_LIST_PAGES):
                    params = {"cursor": cursor} if cursor is not None else None
                    listed = await self._rpc(self._agent_label, "tools/list", params)
                    if not isinstance(listed, Mapping):
                        return tool_names
                    tools_raw = listed.get("tools")
                    if isinstance(tools_raw, list):
                        for entry in tools_raw:
                            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str):
                                tool_names.add(entry["name"])
                    next_cursor = listed.get("nextCursor")
                    if not isinstance(next_cursor, str) or not next_cursor:
                        return tool_names
                    if next_cursor in seen_cursors:
                        logger.warning("Remote Cua tools/list returned a repeated nextCursor")
                        raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
                    seen_cursors.add(next_cursor)
                    cursor = next_cursor
                logger.warning("Remote Cua tools/list exceeded %d pages", _MAX_TOOLS_LIST_PAGES)
                raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
        except TimeoutError:
            logger.warning("Remote Cua tools/list pagination timed out")
            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None

    async def open(self) -> None:
        self._client = await asyncio.to_thread(self._build_client)
        try:
            try:
                async with asyncio.timeout(self._timeout_seconds):
                    health = await self._client.get("/health")
            except (httpx.HTTPError, RuntimeError, TimeoutError) as exc:
                logger.warning("Remote Cua GET /health failed: %s", type(exc).__name__)
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None
            if health.status_code >= 300:
                logger.warning("Remote Cua GET /health returned HTTP %d", health.status_code)
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)

            await self._ensure_handshaked(self._agent_label)
            tool_names = await self._list_all_tool_names()
            if not REQUIRED_DRIVER_TOOLS.issubset(tool_names):
                raise ComputerError(ComputerErrorCode.BACKEND_INCOMPATIBLE)
            self._capabilities = BackendCapabilities(
                human_input=True,
                stream=bool(self._stream_enabled and "get_desktop_state" in tool_names),
            )
        except BaseException:
            await self.close()
            raise

    async def _call(self, tool: str, arguments: dict[str, Any], *, viewer: bool = False) -> DriverCallResult:
        label = self._viewer_label if viewer else self._agent_label
        await self._ensure_handshaked(label)
        result = await self._rpc(label, "tools/call", {"name": tool, "arguments": arguments})
        if not isinstance(result, Mapping):
            raise ComputerError(ComputerErrorCode.BACKEND_ERROR)

        content = result.get("content")
        texts: list[str] = []
        images: list[Frame] = []
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    text_val = block.get("text")
                    if isinstance(text_val, str):
                        texts.append(text_val)
                elif block_type == "image":
                    b64 = block.get("data")
                    if not isinstance(b64, str):
                        b64 = block.get("data_base64")
                    mime = block.get("mimeType")
                    if not isinstance(mime, str):
                        mime = block.get("mime_type")
                    if isinstance(b64, str):
                        compact = b64 if ("\n" not in b64 and "\r" not in b64 and " " not in b64 and "\t" not in b64) else "".join(b64.split())
                        if viewer:
                            if len(compact) > _MAX_FRAME_B64_CHARS:
                                raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
                            try:
                                decoded = base64.b64decode(compact, validate=True)
                            except ValueError:
                                continue
                            if not decoded or len(decoded) > MAX_FRAME_BYTES:
                                raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
                        else:
                            try:
                                decoded = base64.b64decode(compact, validate=True)
                            except ValueError:
                                raise ComputerError(ComputerErrorCode.BACKEND_ERROR) from None
                            if not decoded:
                                raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
                        images.append(Frame(data=decoded, mime_type=mime if isinstance(mime, str) and mime else "image/png"))

        structured = result.get("structuredContent")
        structured_map = structured if isinstance(structured, Mapping) else {}
        is_error = result.get("isError") is True
        return DriverCallResult(
            text="\n".join(texts),
            images=tuple(images),
            structured=structured_map,
            is_error=is_error,
            error_code=None,
        )

    async def close(self) -> None:
        client = self._client
        if client is None:
            return
        self._client = None
        labels = list(self._used_labels)
        self._used_labels.clear()
        self._handshaked_labels.clear()
        self._handshake_locks.clear()
        self._mcp_sessions.clear()
        try:
            for label in labels:
                try:
                    async with asyncio.timeout(2.0):
                        await client.delete(
                            "/mcp",
                            headers={"x-cua-agent-session": label},
                            timeout=2.0,
                        )
                except Exception:
                    pass
        finally:
            try:
                await client.aclose()
            except Exception:
                pass
