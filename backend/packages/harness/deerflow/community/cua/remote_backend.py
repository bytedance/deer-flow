"""Remote Cua desktop backend talking JSON-RPC over HTTP to an external cua-spacesd.

Protocol trap:
- ``DELETE /mcp`` tears down the upstream driver session only when ``x-cua-agent-session``
  is present and ``mcp-session-id`` is OMITTED. Sending both headers together is a no-op in
  ``cua-spacesd`` and would leak the remote desktop session.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import posixpath
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import httpx

from deerflow.community.cua.driver_calls import REQUIRED_DRIVER_TOOLS, CuaDriverBackend, DriverCallResult
from deerflow.computer.backend import BackendCapabilities, Frame
from deerflow.computer.errors import ComputerError, ComputerErrorCode

logger = logging.getLogger(__name__)

_MAX_BODY_BYTES = 32 * 1024 * 1024
_HANDSHAKE_OPTIONAL_STATUSES = frozenset({400, 404, 405})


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


def _parse_sse_rpc_response(raw_text: str, request_id: int) -> dict[str, Any] | None:
    normalized = raw_text.replace("\r\n", "\n")
    for event_block in normalized.split("\n\n"):
        data_lines: list[str] = []
        for line in event_block.split("\n"):
            if line.startswith("data:"):
                value = line[5:]
                if value.startswith(" "):
                    value = value[1:]
                data_lines.append(value)
        if not data_lines:
            continue
        payload_text = "\n".join(data_lines)
        try:
            parsed = json.loads(payload_text)
        except ValueError:
            continue
        if isinstance(parsed, dict) and parsed.get("id") == request_id and ("result" in parsed or "error" in parsed):
            return parsed
    return None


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
    ) -> None:
        super().__init__(stream_max_image_dimension=stream_max_image_dimension)
        self._base_url = base_url.rstrip("/")
        self._target_id = normalize_remote_target_id(self._base_url)
        self._token = token
        self._timeout_seconds = timeout_seconds
        self._agent_label = session_label
        self._viewer_label = f"{session_label}-v"
        self._transport = transport
        self._capabilities = BackendCapabilities(human_input=True, stream=True)
        self._client: httpx.AsyncClient | None = None
        self._rpc_id: int = 0
        self._mcp_sessions: dict[str, str] = {}
        self._used_labels: list[str] = []
        self._handshaked_labels: set[str] = set()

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
            response = await client.post("/mcp", json=body, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Remote Cua POST /mcp failed: %s", type(exc).__name__)
            raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None

        returned_sid = response.headers.get("mcp-session-id")
        if returned_sid:
            self._mcp_sessions[label] = returned_sid

        if len(response.content) > _MAX_BODY_BYTES:
            raise ComputerError(ComputerErrorCode.BACKEND_ERROR)

        if not (200 <= response.status_code < 300):
            logger.warning("Remote Cua POST /mcp returned HTTP %d", response.status_code)
            raise _RemoteHttpStatusError(response.status_code)

        if notification:
            return None

        content_type = response.headers.get("content-type", "").lower()
        if content_type.startswith("text/event-stream"):
            assert req_id is not None
            payload = _parse_sse_rpc_response(response.text, req_id)
            if payload is None:
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)
        else:
            try:
                payload = response.json()
            except ValueError:
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None
            if not isinstance(payload, dict):
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)
            if "id" in payload and payload.get("id") != req_id:
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)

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

    async def open(self) -> None:
        self._client = await asyncio.to_thread(self._build_client)
        try:
            try:
                health = await self._client.get("/health")
            except httpx.HTTPError as exc:
                logger.warning("Remote Cua GET /health failed: %s", type(exc).__name__)
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE) from None
            if health.status_code >= 300:
                logger.warning("Remote Cua GET /health returned HTTP %d", health.status_code)
                raise ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE)

            await self._handshake(self._agent_label)
            listed = await self._rpc(self._agent_label, "tools/list", None)
            tools_raw = listed.get("tools") if isinstance(listed, Mapping) else None
            tool_names = {entry.get("name") for entry in (tools_raw if isinstance(tools_raw, list) else []) if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)}
            if not REQUIRED_DRIVER_TOOLS.issubset(tool_names):
                raise ComputerError(ComputerErrorCode.BACKEND_INCOMPATIBLE)
        except BaseException:
            await self.close()
            raise

    async def _call(self, tool: str, arguments: dict[str, Any], *, viewer: bool = False) -> DriverCallResult:
        label = self._viewer_label if viewer else self._agent_label
        if label not in self._handshaked_labels:
            await self._handshake(label)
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
                        try:
                            decoded = base64.b64decode(b64)
                        except ValueError:
                            continue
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
        self._mcp_sessions.clear()
        try:
            for label in labels:
                try:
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
