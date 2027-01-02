"""Thread and run operations used by IM channels on the DeerFlow Gateway."""

from __future__ import annotations

import dataclasses
import io
import json
from collections.abc import AsyncIterator, Mapping
from datetime import date, datetime, time
from pathlib import PurePath
from typing import Any, NamedTuple
from urllib.parse import quote
from uuid import UUID

import httpx

Headers = Mapping[str, str] | None


class GatewayAPIStatusError(Exception):
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.status_code = response.status_code
        try:
            self.body = response.json()
        except ValueError:
            self.body = response.text
        detail = self.body.get("detail", self.body) if isinstance(self.body, dict) else self.body
        super().__init__(f"HTTP {self.status_code}: {detail or response.reason_phrase}")


class GatewayConflictError(GatewayAPIStatusError):
    """The Gateway returned HTTP 409."""


class GatewayBadRequestError(GatewayAPIStatusError):
    """The Gateway returned HTTP 400."""


class StreamPart(NamedTuple):
    event: str
    data: Any
    id: str | None = None


async def _check_status(response: httpx.Response) -> None:
    if not response.is_success:
        # A rejected stream carries the same FastAPI detail as a JSON request.
        await response.aread()
        error = {400: GatewayBadRequestError, 409: GatewayConflictError}.get(response.status_code, GatewayAPIStatusError)
        raise error(response)


def _thread_path(thread_id: str) -> str:
    segment = quote(thread_id, safe="")
    if segment in (".", ".."):
        segment = segment.replace(".", "%2E")
    return f"/threads/{segment}"


def _json_key(key: Any) -> Any:
    if key is None or isinstance(key, (str, int, float, bool)):
        return key
    if isinstance(key, (date, datetime, time)):
        return key.isoformat()
    if isinstance(key, (UUID, PurePath)):
        return str(key)
    return key


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, (UUID, PurePath)):
        return str(value)
    if isinstance(value, Mapping):
        return {_json_key(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    if not isinstance(value, type):
        if callable(model_dump := getattr(value, "model_dump", None)):
            return _json_safe(model_dump())
        if dataclasses.is_dataclass(value):
            return {field.name: _json_safe(getattr(value, field.name)) for field in dataclasses.fields(value)}
    return value


def _payload(**fields: Any) -> dict[str, Any]:
    # Nested nulls are meaningful, e.g. clearing a thread's model pin.
    return {key: _json_safe(value) for key, value in fields.items() if value is not None}


async def _sse_lines(response: httpx.Response) -> AsyncIterator[str]:
    # httpx.aiter_lines also splits on Unicode separators inside JSON strings.
    decoder = io.IncrementalNewlineDecoder(None, translate=True)
    pending: list[str] = []
    async for chunk in response.aiter_text():
        *lines, tail = decoder.decode(chunk).split("\n")
        for line in lines:
            pending.append(line)
            yield "".join(pending)
            pending.clear()
        pending.append(tail)
    for tail_line in decoder.decode("", final=True).split("\n"):
        if tail_line:
            pending.append(tail_line)
    if pending:
        yield "".join(pending)
    yield ""  # Dispatch a final frame even if the connection ended without a blank line.


async def _stream_parts(response: httpx.Response) -> AsyncIterator[StreamPart]:
    event = ""
    event_id = None
    data: list[str] = []
    async for line in _sse_lines(response):
        if not line:
            if event or data:
                raw = "\n".join(data)
                try:
                    value = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    value = raw
                yield StreamPart(event or "message", value, event_id)
            event = ""
            data.clear()
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
        elif field == "id" and "\0" not in value:
            event_id = value or None


class _Threads:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def create(self, *, thread_id: str | None = None, metadata: dict[str, Any] | None = None, headers: Headers = None) -> dict[str, Any]:
        response = await self._http.post("/threads", json=_payload(thread_id=thread_id or None, metadata=metadata or None), headers=headers)
        await _check_status(response)
        return response.json()

    async def get(self, thread_id: str, *, headers: Headers = None) -> dict[str, Any]:
        response = await self._http.get(_thread_path(thread_id), headers=headers)
        await _check_status(response)
        return response.json()

    async def update(self, thread_id: str, *, metadata: dict[str, Any], headers: Headers = None) -> dict[str, Any]:
        response = await self._http.patch(_thread_path(thread_id), json=_payload(metadata=metadata), headers=headers)
        await _check_status(response)
        return response.json()

    async def delete(self, thread_id: str, *, headers: Headers = None) -> None:
        response = await self._http.delete(_thread_path(thread_id), headers=headers)
        await _check_status(response)

    async def get_state(self, thread_id: str, *, headers: Headers = None) -> dict[str, Any]:
        response = await self._http.get(f"{_thread_path(thread_id)}/state", params={"subgraphs": False}, headers=headers)
        await _check_status(response)
        return response.json()


def _stream_payload(assistant_id: str, **fields: Any) -> dict[str, Any]:
    fields.setdefault("stream_mode", "values")
    fields.setdefault("stream_subgraphs", False)
    fields.setdefault("stream_resumable", False)
    return _payload(assistant_id=assistant_id, **fields)


class _Runs:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def create(self, thread_id: str, assistant_id: str, *, headers: Headers = None, **fields: Any) -> dict[str, Any]:
        response = await self._http.post(f"{_thread_path(thread_id)}/runs", json=_stream_payload(assistant_id, **fields), headers=headers)
        await _check_status(response)
        return response.json()

    async def wait(self, thread_id: str, assistant_id: str, *, headers: Headers = None, **fields: Any) -> dict[str, Any]:
        response = await self._http.post(f"{_thread_path(thread_id)}/runs/wait", json=_payload(assistant_id=assistant_id, **fields), headers=headers)
        await _check_status(response)
        result = response.json()
        # A failed run is a successful HTTP wait with a terminal error envelope.
        if isinstance(result, dict) and isinstance(error := result.get("__error__"), dict):
            raise RuntimeError(f"{error.get('error')}: {error.get('message')}")
        return result

    async def stream(self, thread_id: str, assistant_id: str, *, headers: Headers = None, **fields: Any) -> AsyncIterator[StreamPart]:
        request_headers = {"Accept": "text/event-stream", "Cache-Control": "no-store", **(headers or {})}
        async with self._http.stream("POST", f"{_thread_path(thread_id)}/runs/stream", json=_stream_payload(assistant_id, **fields), headers=request_headers) as response:
            await _check_status(response)
            if response.headers.get("content-type", "").partition(";")[0].strip().lower() != "text/event-stream":
                raise httpx.TransportError("Expected a Gateway event stream", request=response.request)
            async for part in _stream_parts(response):
                yield part


class ChannelGatewayClient:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http
        self.threads = _Threads(http)
        self.runs = _Runs(http)

    async def aclose(self) -> None:
        await self.http.aclose()
