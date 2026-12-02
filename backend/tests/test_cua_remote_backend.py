"""Tests for CuaRemoteBackend JSON-RPC / SSE protocol, session headers, and error mapping."""

from __future__ import annotations

import base64
import json
import logging
import struct
from typing import Any

import httpx
import pytest

from deerflow.community.cua.driver_calls import REQUIRED_DRIVER_TOOLS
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
