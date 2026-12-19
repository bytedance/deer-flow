"""Tests for CuaRemoteBackend JSON-RPC / SSE protocol, session headers, and error mapping."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import struct
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from deerflow.community.cua import remote_backend as remote_backend_module
from deerflow.community.cua.driver_calls import ALLOWED_DRIVER_TOOLS, MAX_FRAME_BYTES, REQUIRED_DRIVER_TOOLS
from deerflow.community.cua.remote_backend import CuaRemoteBackend, normalize_remote_target_id
from deerflow.computer.backend import ActionRequest, HumanInputEvent, ObserveRequest
from deerflow.computer.errors import ComputerError, ComputerErrorCode


def _make_png_header(width: int, height: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"


def _default_tools_list() -> list[dict[str, str]]:
    return [{"name": name} for name in sorted(REQUIRED_DRIVER_TOOLS | {"get_desktop_state"})]


@pytest.mark.asyncio
async def test_remote_open_failures_and_token_redaction(caplog: pytest.LogCaptureFixture):
    secret = "super-secret-cua-token-999"
    caplog.set_level(logging.DEBUG)

    # Health fails with 503
    b_health = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=secret,
        timeout_seconds=5.0,
        session_label="df-lease1",
        transport=httpx.MockTransport(lambda _r: httpx.Response(503)),
    )
    with pytest.raises(ComputerError) as exc_h:
        await b_health.open()
    assert exc_h.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE
    assert secret not in str(exc_h.value)

    # 401 on initialize
    def _unauth(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        return httpx.Response(401)

    b_401 = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=secret,
        timeout_seconds=5.0,
        session_label="df-lease2",
        transport=httpx.MockTransport(_unauth),
    )
    with pytest.raises(ComputerError) as exc_401:
        await b_401.open()
    assert exc_401.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE

    # 3xx not followed
    b_redir = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=secret,
        timeout_seconds=5.0,
        session_label="df-lease3",
        transport=httpx.MockTransport(lambda _r: httpx.Response(302, headers={"location": "https://evil.example"})),
    )
    with pytest.raises(ComputerError) as exc_302:
        await b_redir.open()
    assert exc_302.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE

    # Missing required driver tool -> BACKEND_INCOMPATIBLE
    def _missing_tool(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [{"name": "list_windows"}]}})
        return httpx.Response(200)

    b_incompat = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=secret,
        timeout_seconds=5.0,
        session_label="df-lease4",
        transport=httpx.MockTransport(_missing_tool),
    )
    with pytest.raises(ComputerError) as exc_inc:
        await b_incompat.open()
    assert exc_inc.value.code is ComputerErrorCode.BACKEND_INCOMPATIBLE

    assert secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("init_mode", ["jsonrpc_error", "http_404"])
async def test_remote_open_succeeds_when_initialize_not_supported(init_mode: str):
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            if init_mode == "jsonrpc_error":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": -32601, "message": "not found"}})
            return httpx.Response(404)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        return httpx.Response(200)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token="tok",
        timeout_seconds=5.0,
        session_label="df-initfallback",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    assert backend.capabilities.stream is True
    await backend.close()


@pytest.mark.asyncio
async def test_remote_operations_headers_sse_parity_and_delete_without_mcp_session_id():
    recorded: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []
    png_bytes = _make_png_header(640, 480)
    png_b64 = base64.b64encode(png_bytes).decode("ascii")
    use_sse = False

    def _rpc_response(req_id: int, result: dict[str, Any], *, sid: str | None = None) -> httpx.Response:
        payload = {"jsonrpc": "2.0", "id": req_id, "result": result}
        headers = {"mcp-session-id": sid} if sid else {}
        if use_sse:
            sse = f"event: message\ndata: {json.dumps(payload)}\n\n"
            headers["content-type"] = "text/event-stream"
            return httpx.Response(200, content=sse.encode("utf-8"), headers=headers)
        return httpx.Response(200, json=payload, headers=headers)

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        recorded.append((req.method, req.url.path, dict(req.headers), body))
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        assert body is not None
        method = body["method"]
        if method == "initialize":
            label = req.headers["x-cua-agent-session"]
            return _rpc_response(body["id"], {}, sid=f"mcp-sid-{label}")
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return _rpc_response(body["id"], {"tools": _default_tools_list()})
        if method == "tools/call":
            name = body["params"]["name"]
            if name == "list_windows":
                return _rpc_response(
                    body["id"],
                    {
                        "content": [{"type": "text", "text": "fallback"}],
                        "structuredContent": {
                            "windows": [
                                {"window_id": 42, "pid": 9001, "app_name": "Notes", "title": "Scratch", "is_on_screen": True},
                                {"window_id": 99, "pid": 9002, "app_name": "Hidden", "title": "Off", "is_on_screen": False},
                            ]
                        },
                    },
                )
            if name == "get_window_state":
                return _rpc_response(
                    body["id"],
                    {
                        "content": [
                            {"type": "text", "text": "[0] Button OK"},
                            {"type": "image", "data": png_b64, "mimeType": "image/png"},
                        ],
                        "structuredContent": {
                            "snapshot_id": "s00000042",
                            "tree_markdown": "[0] Button OK",
                            "truncated": False,
                            "returned_element_count": 1,
                            "since_status": "changed",
                        },
                    },
                )
            if name == "get_desktop_state":
                return _rpc_response(
                    body["id"],
                    {
                        "content": [
                            {"type": "image", "data_base64": png_b64, "mime_type": "image/png"},
                        ],
                        "structuredContent": {},
                    },
                )
            return _rpc_response(body["id"], {"content": [], "structuredContent": {"effect": "confirmed"}})
        return httpx.Response(404)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token="tok-abc",
        timeout_seconds=10.0,
        session_label="df-lease99",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()

    # List windows (JSON)
    obs_list = await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
    assert obs_list.kind == "windows"
    assert obs_list.element_count == 1
    assert 'window_id=42 pid=9001 app="Notes" title="Scratch"' in obs_list.text
    assert "Hidden" not in obs_list.text

    # Observe window with JSON, then with SSE -> identical results
    obs_json = await backend.observe(ObserveRequest(42, "OK", True, True, 100, 1024))
    use_sse = True
    obs_sse = await backend.observe(ObserveRequest(42, "OK", True, True, 100, 1024))
    assert obs_json == obs_sse
    assert obs_json.backend_ref == "s00000042"
    assert obs_json.frame is not None
    assert obs_json.frame.width == 640 and obs_json.frame.height == 480
    assert "since_status: changed" in obs_json.text

    # Actions: click element, click xy, type element, type window, key, scroll, drag
    await backend.act(ActionRequest(kind="click", window_id=42, backend_ref="s00000042", element_index=0, button="left"))
    await backend.act(ActionRequest(kind="click", window_id=42, backend_ref="s00000042", x=10.0, y=20.0, button="right", count=2))
    await backend.act(ActionRequest(kind="type", window_id=42, backend_ref="s00000042", element_index=0, text="hi"))
    await backend.act(ActionRequest(kind="type", window_id=42, backend_ref="s00000042", text="there"))
    await backend.act(ActionRequest(kind="key", window_id=42, backend_ref="s00000042", key="Enter", modifiers=("cmd",)))
    await backend.act(ActionRequest(kind="scroll", window_id=42, backend_ref="s00000042", direction="down", amount=5, x=5.0, y=6.0))
    await backend.act(ActionRequest(kind="drag", window_id=42, backend_ref="s00000042", x=1.0, y=2.0, to_x=3.0, to_y=4.0))

    # Viewer frame + human input (distinct x-cua-agent-session label)
    frame = await backend.capture_frame()
    assert frame.width == 640 and frame.height == 480
    await backend.dispatch_human_input(HumanInputEvent(kind="click", x=100.0, y=200.0, button="left", count=1))
    await backend.dispatch_human_input(HumanInputEvent(kind="scroll", x=10.0, y=20.0, direction="up", amount=3))
    await backend.dispatch_human_input(HumanInputEvent(kind="key", key="Escape", modifiers=("ctrl",)))
    await backend.dispatch_human_input(HumanInputEvent(kind="text", text="hello"))

    await backend.close()

    # Verify mcp-session-id echoed on subsequent POST calls
    agent_posts = [(hdrs, body) for method, path, hdrs, body in recorded if method == "POST" and path == "/mcp" and hdrs.get("x-cua-agent-session") == "df-lease99" and body and body["method"] == "tools/call"]
    assert agent_posts
    assert all(hdrs.get("mcp-session-id") == "mcp-sid-df-lease99" for hdrs, _ in agent_posts)
    assert all(hdrs.get("authorization") == "Bearer tok-abc" for hdrs, _ in agent_posts)

    # Verify viewer posts used distinct session label and scope="desktop"
    viewer_posts = [(hdrs, body) for method, path, hdrs, body in recorded if method == "POST" and path == "/mcp" and hdrs.get("x-cua-agent-session") == "df-lease99-v" and body and body["method"] == "tools/call"]
    assert len(viewer_posts) == 5
    human_click = [body["params"]["arguments"] for _, body in viewer_posts if body["params"]["name"] == "click"][0]
    assert human_click == {"scope": "desktop", "x": 100.0, "y": 200.0, "button": "left", "count": 1}

    # Verify window action args use top-level pid/window_id (no nested target object)
    win_clicks = [body["params"]["arguments"] for _, body in agent_posts if body["params"]["name"] == "click"]
    assert win_clicks[0] == {"element_token": "s00000042:0", "button": "left"}
    assert win_clicks[1] == {"pid": 9001, "window_id": 42, "x": 10.0, "y": 20.0, "button": "right", "count": 2}

    # CRITICAL: Every DELETE /mcp carries x-cua-agent-session and NEVER carries mcp-session-id
    deletes = [(hdrs) for method, path, hdrs, _ in recorded if method == "DELETE" and path == "/mcp"]
    assert len(deletes) == 2
    deleted_labels = {hdrs["x-cua-agent-session"] for hdrs in deletes}
    assert deleted_labels == {"df-lease99", "df-lease99-v"}
    for hdrs in deletes:
        assert "mcp-session-id" not in {k.lower() for k in hdrs}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("structured", "is_error", "expected_code"),
    [
        ({"status": "refused", "refusal": {"code": "stale_element_token"}}, False, ComputerErrorCode.STALE_SNAPSHOT),
        ({"code": "stale_revision"}, True, ComputerErrorCode.STALE_SNAPSHOT),
        ({"code": "screenshot_context_missing"}, True, ComputerErrorCode.SCREENSHOT_REQUIRED),
        ({"code": "window_id_not_found"}, True, ComputerErrorCode.WINDOW_NOT_FOUND),
        ({"code": "permission_denied"}, True, ComputerErrorCode.PERMISSION_DENIED),
        ({"code": "bounded_resource_outside_manifest"}, True, ComputerErrorCode.PERMISSION_DENIED),
        ({"code": "session_ended"}, True, ComputerErrorCode.NO_SESSION),
        ({"effect": "refused"}, False, ComputerErrorCode.ACTION_REFUSED),
        ({"error": {"code": "stale_element_token"}}, True, ComputerErrorCode.STALE_SNAPSHOT),
        ({"action": {"effect": "refused", "error": {"code": "stale_revision"}}}, False, ComputerErrorCode.STALE_SNAPSHOT),
        ({"action": {"effect": "refused", "error": {"code": "permission_denied"}}}, False, ComputerErrorCode.PERMISSION_DENIED),
        ({"action": {"effect": "refused"}}, False, ComputerErrorCode.ACTION_REFUSED),
    ],
)
async def test_remote_error_code_mapping_and_non_allowlisted_tool_rejection(
    structured: dict[str, Any],
    is_error: bool,
    expected_code: ComputerErrorCode,
):
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"content": [], "structuredContent": structured, "isError": is_error},
            },
        )

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-err",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        with pytest.raises(ComputerError) as exc_info:
            await backend.act(ActionRequest(kind="click", window_id=1, backend_ref="s1", element_index=0))
        assert exc_info.value.code is expected_code

        with pytest.raises(ComputerError) as exc_disallowed:
            await backend._invoke("run_script", {})
        assert exc_disallowed.value.code is ComputerErrorCode.INTERNAL
    finally:
        await backend.close()


def test_remote_target_id_normalizes_equivalent_urls():
    assert normalize_remote_target_id("HTTP://Desktop.Internal:80/") == "http://desktop.internal"
    assert normalize_remote_target_id("http://desktop.internal") == "http://desktop.internal"
    assert normalize_remote_target_id("HTTPS://HOST:443/sub/") == "https://host/sub"
    assert normalize_remote_target_id("https://host/sub") == "https://host/sub"
    assert normalize_remote_target_id("https://[::1]:443/") == "https://[::1]"
    assert normalize_remote_target_id("https://[::1]:3211/a/../b/") == "https://[::1]:3211/b"

    b1 = CuaRemoteBackend(base_url="HTTP://Desktop.Internal:80/", token=None, timeout_seconds=5.0, session_label="df-1")
    b2 = CuaRemoteBackend(base_url="http://desktop.internal", token=None, timeout_seconds=5.0, session_label="df-2")
    assert b1.target_id == b2.target_id == "http://desktop.internal"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("advertised_tools", "stream_enabled", "expected_stream"),
    [
        (sorted(REQUIRED_DRIVER_TOOLS), True, False),
        (sorted(REQUIRED_DRIVER_TOOLS | {"get_desktop_state"}), True, True),
        (sorted(REQUIRED_DRIVER_TOOLS | {"get_desktop_state"}), False, False),
    ],
)
async def test_p2_w2_remote_stream_capability_reflects_tools_list_and_config(
    advertised_tools: list[str],
    stream_enabled: bool,
    expected_stream: bool,
):
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [{"name": n} for n in advertised_tools]}},
            )
        return httpx.Response(404)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-stream-cap",
        transport=httpx.MockTransport(_handler),
        stream_enabled=stream_enabled,
    )
    assert backend.capabilities.stream is False
    await backend.open()
    try:
        assert backend.capabilities.stream is expected_stream
    finally:
        await backend.close()


class _ChunkedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, hang_after: asyncio.Event | None = None) -> None:
        self._chunks = chunks
        self._hang_after = hang_after
        self.chunks_yielded = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.chunks_yielded += 1
            yield chunk
        if self._hang_after is not None:
            await self._hang_after.wait()

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
@pytest.mark.parametrize("as_sse", [False, True])
async def test_p2_7_streaming_enforces_max_body_bytes_incrementally(
    monkeypatch: pytest.MonkeyPatch,
    as_sse: bool,
):
    monkeypatch.setattr(remote_backend_module, "_MAX_BODY_BYTES", 512)
    oversized_stream = _ChunkedAsyncStream([b"x" * 200] * 10)

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        headers = {"content-type": "text/event-stream"} if as_sse else {"content-type": "application/json"}
        return httpx.Response(200, headers=headers, stream=oversized_stream)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-maxbody",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        with pytest.raises(ComputerError) as exc_info:
            await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
        assert exc_info.value.code is ComputerErrorCode.BACKEND_ERROR
        # Stopped reading on chunk 3 (600 > 512) instead of buffering all 10 chunks
        assert oversized_stream.chunks_yielded == 3
        assert oversized_stream.closed is True
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_p2_7_sse_returns_immediately_on_matching_req_id_without_waiting_for_eof():
    never_eof = asyncio.Event()
    active_stream: list[_ChunkedAsyncStream] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        payload = {
            "jsonrpc": "2.0",
            "id": body["id"],
            "result": {
                "content": [],
                "structuredContent": {"windows": [{"window_id": 7, "pid": 88, "app_name": "Editor", "title": "Main", "is_on_screen": True}]},
            },
        }
        stream = _ChunkedAsyncStream(
            [
                b'event: notification\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n',
                f"event: message\ndata: {json.dumps(payload)}\n\n".encode(),
            ],
            hang_after=never_eof,
        )
        active_stream.append(stream)
        return httpx.Response(200, headers={"content-type": "text/event-stream; charset=utf-8"}, stream=stream)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-sse-early",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        obs = await asyncio.wait_for(backend.observe(ObserveRequest(None, None, False, False, 250, 1280)), timeout=2.0)
        assert obs.kind == "windows"
        assert obs.element_count == 1
        assert 'window_id=7 pid=88 app="Editor" title="Main"' in obs.text
        assert active_stream and active_stream[0].closed is True
    finally:
        never_eof.set()
        await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("viewer", [True, False], ids=["viewer", "agent"])
@pytest.mark.parametrize("image_kind", ["malformed", "empty", "whitespace", "corrupt", "valid", "wrapped"])
async def test_remote_image_decoding(viewer: bool, image_kind: str):
    png_bytes = _make_png_header(320, 240)
    encoded = base64.b64encode(png_bytes).decode("ascii")
    image_data = {
        "malformed": "!!!!",
        "empty": "",
        "whitespace": " \r\n\t",
        "corrupt": encoded + "!!!!",
        "valid": encoded,
        "wrapped": f" \t{encoded[:16]}\r\n{encoded[16:]}\n",
    }[image_kind]
    image_calls = []

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        if body["params"]["name"] == "list_windows":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"structuredContent": {"windows": [{"window_id": 7, "pid": 88}]}}})
        image_calls.append(body["params"])
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "content": [{"type": "image", "data": image_data, "mimeType": "image/png"}],
                    "structuredContent": {},
                },
            },
        )

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-invalid-frame",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        operation = backend.capture_frame() if viewer else backend.observe(ObserveRequest(window_id=7, query=None, since_latest=False, include_screenshot=True, max_elements=250, max_image_dimension=1280))
        if image_kind in {"valid", "wrapped"}:
            result = await operation
            frame = result if viewer else result.frame
            assert frame is not None
            assert frame.data == png_bytes
            assert (frame.width, frame.height) == (320, 240)
        else:
            with pytest.raises(ComputerError) as exc_info:
                await operation
            assert exc_info.value.code is ComputerErrorCode.BACKEND_ERROR
        assert len(image_calls) == 1
        assert image_calls[0]["name"] == ("get_desktop_state" if viewer else "get_window_state")
        if not viewer:
            assert image_calls[0]["arguments"]["include_screenshot"] is True
    finally:
        await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("frame_size", [MAX_FRAME_BYTES + 1, MAX_FRAME_BYTES + 64])
async def test_p2_7_capture_frame_rejects_oversized_frame_bytes(frame_size: int):
    oversized_b64 = base64.b64encode(b"\x00" * frame_size).decode("ascii")

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "content": [{"type": "image", "data": oversized_b64, "mimeType": "image/png"}],
                    "structuredContent": {},
                },
            },
        )

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-bigframe",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        with pytest.raises(ComputerError) as exc_info:
            await backend.capture_frame()
        assert exc_info.value.code is ComputerErrorCode.BACKEND_ERROR
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_p2_7_concurrent_viewer_calls_serialize_lazy_handshake():
    png_b64 = base64.b64encode(_make_png_header(320, 240)).decode("ascii")
    viewer_init_started = asyncio.Event()
    allow_viewer_init = asyncio.Event()
    viewer_init_count = 0

    async def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal viewer_init_count
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        label = req.headers.get("x-cua-agent-session")
        method = body["method"]
        if method == "initialize":
            if label == "df-concurrent-v":
                viewer_init_count += 1
                viewer_init_started.set()
                await allow_viewer_init.wait()
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}}, headers={"mcp-session-id": f"sid-{label}"})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        if method == "tools/call":
            name = body["params"]["name"]
            if name == "get_desktop_state":
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": body["id"],
                        "result": {
                            "content": [{"type": "image", "data": png_b64, "mimeType": "image/png"}],
                            "structuredContent": {},
                        },
                    },
                )
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"content": [], "structuredContent": {"effect": "confirmed"}}},
            )
        return httpx.Response(404)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-concurrent",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        frame_task = asyncio.create_task(backend.capture_frame())
        await viewer_init_started.wait()
        input_task = asyncio.create_task(backend.dispatch_human_input(HumanInputEvent(kind="click", x=10.0, y=20.0, button="left", count=1)))
        await asyncio.sleep(0.02)
        allow_viewer_init.set()
        frame, _ = await asyncio.gather(frame_task, input_task)
        assert frame.width == 320 and frame.height == 240
        assert viewer_init_count == 1
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_p2_7_closed_httpx_client_runtime_error_maps_to_backend_unavailable():
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"content": [], "structuredContent": {"windows": []}}})

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-closed-client",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    assert backend._client is not None
    # Simulate client closed mid-flight while backend still holds reference
    await backend._client.aclose()
    try:
        with pytest.raises(ComputerError) as exc_info:
            await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
        assert exc_info.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_p2_8_remote_since_latest_uses_tree_diff_without_snapshot_id_leak():
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        name = body["params"]["name"]
        if name == "list_windows":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "content": [],
                        "structuredContent": {"windows": [{"window_id": 42, "pid": 9001, "app_name": "Notes", "title": "Doc", "is_on_screen": True}]},
                    },
                },
            )
        if name == "get_window_state":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {
                        "content": [{"type": "text", "text": "snapshot_id=s00000777\n+ [2] Button Apply"}],
                        "structuredContent": {
                            "snapshot_id": "s00000777",
                            "tree_markdown": "",
                            "tree_diff": "+ [2] Button Apply",
                            "since_status": "changed",
                            "returned_element_count": 1,
                        },
                    },
                },
            )
        return httpx.Response(404)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-diff",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        obs = await backend.observe(ObserveRequest(42, None, True, False, 250, 1280))
        assert obs.text == "+ [2] Button Apply\nsince_status: changed"
        assert "s00000777" not in obs.text
        assert obs.backend_ref == "s00000777"
    finally:
        await backend.close()


def _encode_http_chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"


class _SlowDripAsyncStream(httpx.AsyncByteStream):
    def __init__(self, *, chunk: bytes, interval: float, total_duration: float, final_chunk: bytes = b"") -> None:
        self._chunk = chunk
        self._interval = interval
        self._total_duration = total_duration
        self._final_chunk = final_chunk
        self.chunks_yielded = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._total_duration
        while loop.time() < deadline:
            self.chunks_yielded += 1
            yield self._chunk
            await asyncio.sleep(self._interval)
        if self._final_chunk:
            self.chunks_yielded += 1
            yield self._final_chunk

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_r2_real_tcp_sse_heartbeats_cannot_extend_initialize_past_timeout():
    heartbeats_sent = 0
    init_result_sent = False
    delete_received = False
    handler_tasks: set[asyncio.Task[None]] = set()
    active_writers: set[asyncio.StreamWriter] = set()

    async def _handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal heartbeats_sent, init_result_sent, delete_received
        task = asyncio.current_task()
        if task is not None:
            handler_tasks.add(task)
        active_writers.add(writer)
        try:
            try:
                raw_head = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            header_lines = raw_head.decode("latin-1").split("\r\n")
            method, path, _ = header_lines[0].split(" ", 2)
            content_length = 0
            for line in header_lines[1:]:
                if line.lower().startswith("content-length:"):
                    content_length = int(line.split(":", 1)[1].strip())
            body_bytes = await reader.readexactly(content_length) if content_length > 0 else b""

            if method == "GET" and path == "/health":
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
                await writer.drain()
                return

            if method == "DELETE" and path == "/mcp":
                delete_received = True
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return

            if method == "POST" and path == "/mcp":
                payload = json.loads(body_bytes)
                rpc_method = payload.get("method")
                req_id = payload.get("id")
                if rpc_method == "initialize":
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    loop = asyncio.get_running_loop()
                    stream_deadline = loop.time() + 0.5
                    try:
                        while loop.time() < stream_deadline:
                            writer.write(_encode_http_chunk(b": keepalive\n\n"))
                            await writer.drain()
                            heartbeats_sent += 1
                            await asyncio.sleep(0.03)
                        result_event = f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': {}})}\n\n".encode()
                        writer.write(_encode_http_chunk(result_event) + b"0\r\n\r\n")
                        await writer.drain()
                        init_result_sent = True
                    except (ConnectionError, OSError):
                        return
                    return
                if rpc_method == "notifications/initialized":
                    writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return
                if rpc_method == "tools/list":
                    resp_body = json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"tools": _default_tools_list()}}).encode()
                    writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(resp_body)}\r\nConnection: close\r\n\r\n".encode("ascii") + resp_body)
                    await writer.drain()
                    return

            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        except asyncio.CancelledError:
            raise
        except (ConnectionError, OSError):
            pass
        finally:
            active_writers.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except BaseException:
                pass
            if task is not None:
                handler_tasks.discard(task)

    server = await asyncio.start_server(_handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    backend = CuaRemoteBackend(
        base_url=f"http://127.0.0.1:{port}",
        token=None,
        timeout_seconds=0.15,
        session_label="df-tcp-heartbeat",
    )
    try:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(ComputerError) as exc_info:
            await backend.open()
        elapsed = loop.time() - started
        assert exc_info.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE
        assert elapsed < 0.45
        assert init_result_sent is False
        assert heartbeats_sent >= 2
        assert backend._client is None
        assert delete_received is True
    finally:
        await backend.close()
        server.close()
        for writer in list(active_writers):
            writer.close()
        pending = [task for task in list(handler_tasks) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await server.wait_closed()


@pytest.mark.asyncio
async def test_r2_sse_heartbeats_past_timeout_fail_tools_call_and_allow_subsequent_request():
    call_count = 0
    stalled_stream: _SlowDripAsyncStream | None = None

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_count, stalled_stream
        if req.url.path == "/health":
            return httpx.Response(200)
        if req.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": _default_tools_list()}})
        call_count += 1
        payload = {
            "jsonrpc": "2.0",
            "id": body["id"],
            "result": {
                "content": [],
                "structuredContent": {"windows": [{"window_id": 7, "pid": 88, "app_name": "Editor", "title": "Main", "is_on_screen": True}]},
            },
        }
        if call_count == 1:
            final_event = f"event: message\ndata: {json.dumps(payload)}\n\n".encode()
            stalled_stream = _SlowDripAsyncStream(chunk=b": keepalive\n\n", interval=0.03, total_duration=0.5, final_chunk=final_event)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stalled_stream)
        return httpx.Response(200, json=payload)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=0.15,
        session_label="df-sse-timeout",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        with pytest.raises(ComputerError) as exc_info:
            await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
        assert exc_info.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE
        assert stalled_stream is not None
        assert stalled_stream.chunks_yielded >= 2
        assert stalled_stream.closed is True

        obs = await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
        assert obs.kind == "windows"
        assert obs.element_count == 1
        assert 'window_id=7 pid=88 app="Editor" title="Main"' in obs.text
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_r2_slow_drip_health_body_exceeding_timeout_fails_and_closes_client():
    health_stream = _SlowDripAsyncStream(chunk=b" ", interval=0.03, total_duration=0.5, final_chunk=b"ok")
    mcp_called = False

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal mcp_called
        if req.url.path == "/health":
            return httpx.Response(200, stream=health_stream)
        mcp_called = True
        return httpx.Response(404)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=0.15,
        session_label="df-health-timeout",
        transport=httpx.MockTransport(_handler),
    )
    try:
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(ComputerError) as exc_info:
            await backend.open()
        elapsed = loop.time() - started
        assert exc_info.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE
        assert elapsed < 0.45
        assert health_stream.chunks_yielded >= 2
        assert health_stream.closed is True
        assert mcp_called is False
        assert backend._client is None
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_open_follows_tools_list_pagination_for_required_and_stream_tools():
    seen_cursors: list[str | None] = []
    required_sorted = sorted(REQUIRED_DRIVER_TOOLS)
    page1_tools = required_sorted[:-2]
    page2_tools = required_sorted[-2:]

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            params = body.get("params") or {}
            cursor = params.get("cursor")
            seen_cursors.append(cursor)
            if cursor is None:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": n} for n in page1_tools], "nextCursor": "page-2"}},
                )
            if cursor == "page-2":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": n} for n in page2_tools], "nextCursor": "page-3"}},
                )
            if cursor == "page-3":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "get_desktop_state"}]}},
                )
        return httpx.Response(404)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-paginated",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        assert seen_cursors == [None, "page-2", "page-3"]
        assert backend.capabilities.stream is True
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_open_rejects_cyclic_tools_list_next_cursor():
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": "list_windows"}], "nextCursor": "loop-cursor"}},
            )
        return httpx.Response(404)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-cyclic",
        transport=httpx.MockTransport(_handler),
    )
    with pytest.raises(ComputerError) as exc_info:
        await backend.open()
    assert exc_info.value.code is ComputerErrorCode.BACKEND_ERROR
    assert backend._client is None


@pytest.mark.asyncio
@pytest.mark.parametrize("list_format", ["object_text", "array_text"])
async def test_mcp_2025_03_26_json_text_list_windows_and_window_state(list_format: str):
    """Servers returning MCP 2025-03-26 JSON text without structuredContent must populate window PIDs and observe/act cleanly."""
    windows_payload = [{"window_id": 101, "pid": 4242, "app_name": "Editor", "title": "Draft.md"}]
    list_text = json.dumps({"windows": windows_payload}) if list_format == "object_text" else json.dumps(windows_payload)
    seen_window_calls: list[dict[str, object]] = []
    observe_count = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal observe_count
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        body = json.loads(req.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": [{"name": n} for n in sorted(ALLOWED_DRIVER_TOOLS)]}})
        if method == "tools/call":
            tool_name = body["params"]["name"]
            args = body["params"]["arguments"]
            if tool_name == "list_windows":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": list_text}]}},
                )
            if tool_name == "get_window_state":
                observe_count += 1
                seen_window_calls.append(args)
                if observe_count == 1:
                    window_text = json.dumps({"tree_markdown": "[0] Document 'Hello'", "snapshot_id": "s_text_1", "returned_element_count": 1})
                else:
                    # Arbitrary JSON displayed in the window (without driver schema keys) must remain plain screen text.
                    window_text = json.dumps({"user": "alice", "amount": 42})
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": window_text}]}},
                )
            if tool_name == "type_text":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"effect": "confirmed"})}]}},
                )
        return httpx.Response(404)

    backend = CuaRemoteBackend(
        base_url="https://desktop.internal:3211",
        token=None,
        timeout_seconds=5.0,
        session_label="df-text-json",
        transport=httpx.MockTransport(_handler),
    )
    await backend.open()
    try:
        listed = await backend.observe(ObserveRequest(None, None, False, False, 250, 1280))
        assert listed.kind == "windows"
        assert 'window_id=101 pid=4242 app="Editor" title="Draft.md"' in listed.text

        win_obs = await backend.observe(ObserveRequest(101, None, False, False, 250, 1280))
        assert win_obs.kind == "window"
        assert win_obs.text == "[0] Document 'Hello'"
        assert win_obs.backend_ref == "s_text_1"
        assert seen_window_calls == [
            {
                "pid": 4242,
                "window_id": 101,
                "tree_format": "markdown",
                "include_accessibility_tree": True,
                "include_screenshot": False,
                "max_elements": 250,
            }
        ]

        plain_json_obs = await backend.observe(ObserveRequest(101, None, False, False, 250, 1280))
        assert plain_json_obs.text == '{"user": "alice", "amount": 42}'
        assert plain_json_obs.backend_ref is None

        outcome = await backend.act(ActionRequest(kind="type", window_id=101, backend_ref="s_text_1", element_index=0, text="hi"))
        assert outcome.effect == "confirmed"
    finally:
        await backend.close()
