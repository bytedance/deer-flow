"""Desktop bridge (`docker/desktop-bridge/bridge.py`): the pure-MIT `remote_cua` runtime."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
import os
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml
from support.shell import require_script_bash

from deerflow.community.cua.driver_calls import ALLOWED_DRIVER_TOOLS
from deerflow.community.cua.installer import PINNED_CUA_DRIVER_VERSION, PINNED_WHEELS
from deerflow.community.cua.remote_backend import CuaRemoteBackend
from deerflow.computer.backend import ActionRequest, HumanInputEvent, ObserveRequest
from deerflow.computer.errors import ComputerError, ComputerErrorCode

REPO_ROOT = Path(__file__).resolve().parents[2]
BRIDGE_DIR = REPO_ROOT / "docker" / "desktop-bridge"
TOKEN = "t" * 40
AUTH = {"authorization": f"Bearer {TOKEN}"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 1280, 800) + b"\x08\x02\x00\x00\x00"


@pytest.fixture(scope="module")
def bridge_module():
    spec = importlib.util.spec_from_file_location("desktop_bridge_under_test", BRIDGE_DIR / "bridge.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


class FakeDriver:
    """Stands in for `cua-driver serve`: records what reaches it and answers like it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.methods: list[str] = []
        self.headers: list[httpx.Headers] = []
        self.fail_next: list[str] = []
        self.tool_errors: set[str] = set()
        self.snapshot = 0
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("refused", request=request)
        if request.method != "POST":
            return httpx.Response(405)
        body = json.loads(request.content)
        method = body["method"]
        self.methods.append(method)
        self.headers.append(request.headers)
        if method == "notifications/initialized":
            return httpx.Response(202)
        if self.fail_next and self.fail_next[0] == method:
            self.fail_next.pop(0)
            raise httpx.ReadError("connection lost", request=request)

        def reply(result: Any, **headers: str) -> httpx.Response:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}, headers=headers)

        if method == "initialize":
            return reply({"protocolVersion": "2025-03-26", "capabilities": {"tools": {}, "resources": {}}, "instructions": "driver"}, **{"mcp-session-id": f"sid-{len(self.methods)}"})
        if method == "tools/list":
            names = [*sorted(ALLOWED_DRIVER_TOOLS), "launch_app", "kill_app", "clipboard_read", "run_script", "install_extension"]
            return reply({"tools": [{"name": name} for name in names]})
        name, arguments = body["params"]["name"], body["params"]["arguments"]
        self.calls.append((name, arguments))
        if name in self.tool_errors:
            return reply({"isError": True, "content": [{"type": "text", "text": "refused"}], "structuredContent": {"code": "background_unavailable"}})
        if name == "list_windows":
            return reply({"content": [], "structuredContent": {"windows": [{"window_id": 7, "pid": 42, "app_name": "firefox-esr", "title": "Home", "is_on_screen": True}]}})
        if name == "get_window_state":
            self.snapshot += 1
            snapshot_id = f"s{self.snapshot:08d}"
            return reply({"content": [{"type": "text", "text": f"snapshot_id={snapshot_id}"}], "structuredContent": {"snapshot_id": snapshot_id, "tree_markdown": '- [3] entry "Search"', "returned_element_count": 1}})
        if name == "get_desktop_state":
            return reply({"content": [{"type": "image", "mimeType": "image/png", "data": base64.b64encode(PNG).decode()}], "structuredContent": {"screenshot_width": 1280, "screenshot_height": 800}})
        return reply({"content": [{"type": "text", "text": "done"}], "structuredContent": {"effect": "unverifiable"}})


def _settings(bridge_module, **overrides: Any):
    return bridge_module.BridgeSettings(**{"token": TOKEN, "upstream_token": "inner-token", **overrides})


def _client(bridge_module, driver: FakeDriver, **overrides: Any) -> httpx.AsyncClient:
    app = bridge_module.create_app(_settings(bridge_module, **overrides), transport=httpx.MockTransport(driver))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge")
    client.bridge = app.state.bridge  # type: ignore[attr-defined]
    return client


async def _rpc(client: httpx.AsyncClient, method: str, params: Any = None, *, label: str = "df-lease", request_id: int = 1) -> httpx.Response:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return await client.post("/mcp", json=body, headers={**AUTH, "x-cua-agent-session": label})


async def _call(client: httpx.AsyncClient, name: str, arguments: dict[str, Any], *, label: str = "df-lease") -> dict[str, Any]:
    response = await _rpc(client, "tools/call", {"name": name, "arguments": arguments}, label=label)
    assert response.status_code == 200
    return response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize(("prefix", "status"), [("id: 1\r\ndata:", 200), ("data: {broken", 502), ("data:   ", 502), ("\ufeffdata: {broken", 502)])
async def test_initialize_with_sse_events(bridge_module, prefix, status):
    class SseDriver(FakeDriver):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            reply = super().__call__(request)
            if json.loads(request.content)["method"] != "initialize":
                return reply
            data = json.dumps(reply.json(), indent=2)
            other = 'data: {"jsonrpc":"2.0","id":-1,"result":{"protocolVersion":"wrong"}}'
            body = f"{prefix}\r\n\r\n{other}\r\n\r\n" + "".join(f"data: {line}\r\n" for line in data.splitlines()) + "\r\n"
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    async with _client(bridge_module, SseDriver()) as client:
        response = await _rpc(client, "initialize", {})
        assert response.status_code == status
        if status == 200:
            assert response.json()["result"]["protocolVersion"] == "2025-03-26"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ping_prefix", "return_error"),
    [
        ("\ufeffdata: ", False),
        ("multiline", False),
        ("data: ", True),
    ],
    ids=["bom-ping-then-result", "multiline-ping-then-result", "ping-then-error"],
)
async def test_sse_skips_same_id_server_request_until_response(bridge_module, ping_prefix, return_error):
    class PingBeforeReplyDriver(FakeDriver):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            reply = super().__call__(request)
            req = json.loads(request.content)
            if req["method"] != "tools/call":
                return reply
            upstream_id = req["id"]
            ping = {"jsonrpc": "2.0", "id": upstream_id, "method": "ping"}
            if ping_prefix == "multiline":
                ping_event = "".join(f"data: {line}\r\n" for line in json.dumps(ping, indent=2).splitlines()) + "\r\n"
            else:
                ping_event = f"{ping_prefix}{json.dumps(ping)}\r\n\r\n"
            final = {"jsonrpc": "2.0", "id": upstream_id, "error": {"code": -32000, "message": "driver busy"}} if return_error else reply.json()
            reply_event = "".join(f"data: {line}\r\n" for line in json.dumps(final, indent=2).splitlines()) + "\r\n"
            return httpx.Response(200, text=ping_event + reply_event, headers={"content-type": "text/event-stream"})

    async with _client(bridge_module, PingBeforeReplyDriver()) as client:
        response = await _rpc(client, "tools/call", {"name": "list_windows", "arguments": {}}, request_id=42)
        assert response.status_code == 200
        payload = response.json()
        assert payload["id"] == 42
        assert "method" not in payload
        if return_error:
            assert payload["error"] == {"code": -32000, "message": "driver busy"}
        else:
            assert payload["result"]["structuredContent"]["windows"][0]["window_id"] == 7


def test_settings_refuse_an_unsafe_bridge(bridge_module):
    with pytest.raises(bridge_module.BridgeConfigError, match="at least 32"):
        bridge_module.BridgeSettings(token="short")
    with pytest.raises(bridge_module.BridgeConfigError, match="at least 32"):
        bridge_module.BridgeSettings.from_env({})
    with pytest.raises(bridge_module.BridgeConfigError, match="DESKTOP_BRIDGE_TOKEN_TYPE"):
        bridge_module.BridgeSettings.from_env({"CUA_ENV_TOKEN": TOKEN, "DESKTOP_BRIDGE_TOKEN_TYPE": "typo"})
    with pytest.raises(bridge_module.BridgeConfigError, match="must be a number"):
        bridge_module.BridgeSettings.from_env({"CUA_ENV_TOKEN": TOKEN, "DESKTOP_BRIDGE_IDLE_SECONDS": "soon"})

    settings = bridge_module.BridgeSettings.from_env({"CUA_ENV_TOKEN": TOKEN, "DESKTOP_DRIVER_PORT": "7001", "DESKTOP_DRIVER_TOKEN": "inner", "DESKTOP_BRIDGE_RESET_COMMAND": "/usr/local/bin/desktop-reset --now"})
    assert settings.token == TOKEN
    assert settings.upstream_url == "http://127.0.0.1:7001"
    assert settings.reset_command == ("/usr/local/bin/desktop-reset", "--now")
    assert bridge_module.BridgeSettings.from_env({"DESKTOP_BRIDGE_TOKEN": "b" * 32, "CUA_ENV_TOKEN": TOKEN}).token == "b" * 32
    assert TOKEN not in repr(settings) and "inner" not in repr(settings)


@pytest.mark.asyncio
async def test_bearer_token_guards_mcp_and_health_reports_the_driver(bridge_module):
    driver = FakeDriver()
    async with _client(bridge_module, driver) as client:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        assert (await client.post("/mcp", json=body)).status_code == 401
        assert (await client.post("/mcp", json=body, headers={"authorization": "Bearer " + "x" * 40})).status_code == 401
        assert (await client.post("/mcp", json=body, headers={"authorization": "Bearer inner-token"})).status_code == 401
        assert (await client.delete("/mcp")).status_code == 401
        assert driver.methods == []

        assert (await client.post("/mcp", json=body, headers={**AUTH, "x-cua-agent-session": "bad label"})).status_code == 400
        assert (await client.post("/mcp", content=b"{", headers=AUTH)).status_code == 400
        assert (await client.post("/mcp", content=b"x" * (bridge_module.MAX_REQUEST_BYTES + 1), headers=AUTH)).status_code == 413

        assert (await client.get("/health")).status_code == 200
        driver.down = True
        assert (await client.get("/health")).status_code == 503


@pytest.mark.asyncio
async def test_only_deerflow_tools_and_arguments_reach_the_driver(bridge_module):
    driver = FakeDriver()
    async with _client(bridge_module, driver) as client:
        listed = (await _rpc(client, "tools/list")).json()["result"]["tools"]
        assert {tool["name"] for tool in listed} == set(bridge_module.ALLOWED_ARGUMENTS) == set(ALLOWED_DRIVER_TOOLS)

        initialized = (await _rpc(client, "initialize", {"protocolVersion": "2025-03-26"})).json()["result"]
        assert initialized["capabilities"] == {"tools": {}}

        for tool in ("launch_app", "run_script", "clipboard_read", "install_extension", "end_session"):
            refused = await _call(client, tool, {})
            assert refused["error"]["code"] == -32601
        for tool, arguments in (
            ("get_window_state", {"pid": 42, "window_id": 7, "screenshot_out_file": "/tmp/x.png"}),
            ("get_desktop_state", {"session": "df-other"}),
            ("click", {"x": 1, "y": 2, "delivery_mode": "background"}),
            ("type_text", {"text": "a", "delay_ms": 5}),
        ):
            refused = await _call(client, tool, arguments)
            assert refused["error"]["code"] == -32602
        assert (await _rpc(client, "resources/list")).json()["error"]["code"] == -32601
        assert driver.calls == []
        assert all(headers["authorization"] == "Bearer inner-token" for headers in driver.headers)


@pytest.mark.asyncio
async def test_actions_run_in_the_foreground_and_reads_are_untouched(bridge_module):
    driver = FakeDriver()
    async with _client(bridge_module, driver) as client:
        await _call(client, "list_windows", {})
        await _call(client, "get_desktop_state", {"max_image_dimension": 1280})
        await _call(client, "press_key", {"key": "a", "modifiers": ["ctrl"], "pid": 42, "window_id": 7})
        await _call(client, "click", {"scope": "desktop", "x": 5, "y": 6, "button": "left", "count": 1})
        await _call(client, "scroll", {"pid": 42, "window_id": 7, "direction": "down", "by": "line", "amount": 3})
        await _call(client, "drag", {"pid": 42, "window_id": 7, "from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4})

    assert driver.calls[0] == ("list_windows", {})
    assert driver.calls[1] == ("get_desktop_state", {"max_image_dimension": 1280})
    assert [arguments["delivery_mode"] for _name, arguments in driver.calls[2:]] == ["foreground"] * 4
    assert driver.calls[3][1]["scope"] == "desktop"


@pytest.mark.asyncio
async def test_typing_by_element_token_clicks_the_element_then_types_real_keys(bridge_module):
    driver = FakeDriver()
    async with _client(bridge_module, driver) as client:
        await _call(client, "get_window_state", {"pid": 42, "window_id": 7, "tree_format": "markdown"})
        typed = await _call(client, "type_text", {"text": "hello", "element_token": "s00000001:3"})
        assert typed["id"] == 1 and typed["result"]["structuredContent"]["effect"] == "unverifiable"
        assert driver.calls[1:] == [
            ("click", {"element_token": "s00000001:3", "button": "left", "delivery_mode": "foreground"}),
            ("type_text", {"text": "hello", "pid": 42, "window_id": 7, "delivery_mode": "foreground"}),
        ]

        # A token the bridge never saw goes through unchanged, so the driver reports it stale.
        await _call(client, "type_text", {"text": "x", "element_token": "s99999999:1"})
        assert driver.calls[-1] == ("type_text", {"text": "x", "element_token": "s99999999:1", "delivery_mode": "foreground"})

        # The viewer has its own driver connection and cannot use the agent's snapshot.
        await _call(client, "type_text", {"text": "x", "element_token": "s00000001:3"}, label="df-lease-v")
        assert driver.calls[-1][1].get("element_token") == "s00000001:3"

        # When the element cannot be clicked, nothing is typed anywhere.
        driver.tool_errors.add("click")
        before = len(driver.calls)
        failed = await _call(client, "type_text", {"text": "secret", "element_token": "s00000001:3"})
        assert failed["result"]["isError"] is True
        assert [name for name, _arguments in driver.calls[before:]] == ["click"]

    passthrough = FakeDriver()
    async with _client(bridge_module, passthrough, token_type_mode="passthrough") as client:
        await _call(client, "get_window_state", {"pid": 42, "window_id": 7})
        await _call(client, "type_text", {"text": "hello", "element_token": "s00000001:3"})
        assert passthrough.calls[-1] == ("type_text", {"text": "hello", "element_token": "s00000001:3", "delivery_mode": "foreground"})


@pytest.mark.asyncio
async def test_each_label_keeps_its_own_driver_session_until_deleted(bridge_module):
    driver = FakeDriver()
    async with _client(bridge_module, driver) as client:
        bridge = client.bridge  # type: ignore[attr-defined]
        await _call(client, "list_windows", {}, label="df-a")
        await _call(client, "list_windows", {}, label="df-a")
        await _call(client, "get_desktop_state", {}, label="df-a-v")
        assert driver.methods.count("initialize") == 2
        agent, viewer = bridge._sessions["df-a"], bridge._sessions["df-a-v"]
        assert agent.client is not viewer.client
        assert agent.mcp_session_id != viewer.mcp_session_id
        sent = [headers.get("mcp-session-id") for headers, method in zip(driver.headers, driver.methods) if method == "tools/call"]
        assert sent == [agent.mcp_session_id, agent.mcp_session_id, viewer.mcp_session_id]

        assert (await client.delete("/mcp", headers={**AUTH, "x-cua-agent-session": "df-a"})).status_code == 204
        assert agent.client.is_closed and "df-a" not in bridge._sessions
        assert (await client.delete("/mcp", headers={**AUTH, "x-cua-agent-session": "df-a"})).status_code == 204
        await _call(client, "list_windows", {}, label="df-a")
        assert driver.methods.count("initialize") == 3

        assert (await _rpc(client, "ping", label="df-a-v-v")).status_code == 503
        assert (await _rpc(client, "ping", label="df-another")).status_code == 503


@pytest.mark.asyncio
async def test_a_lost_connection_retries_reads_but_never_repeats_an_action(bridge_module, caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.DEBUG)
    driver = FakeDriver()
    async with _client(bridge_module, driver) as client:
        await _call(client, "get_window_state", {"pid": 42, "window_id": 7})
        driver.fail_next = ["tools/call"]
        windows = await _call(client, "list_windows", {})
        assert "windows" in windows["result"]["structuredContent"]
        assert driver.methods.count("initialize") == 2
        # The driver forgot the old session with its connection, so the bridge forgets its snapshots.
        assert client.bridge._sessions["df-lease"].snapshots == {}  # type: ignore[attr-defined]

        driver.fail_next = ["tools/call"]
        before = len(driver.methods)
        response = await _rpc(client, "tools/call", {"name": "type_text", "arguments": {"text": "p4ss-w0rd-typed", "pid": 42, "window_id": 7}})
        assert response.status_code == 502
        assert driver.methods[before:].count("tools/call") == 1

        driver.down = True
        assert (await _rpc(client, "tools/call", {"name": "list_windows", "arguments": {}})).status_code == 502
        assert (await _rpc(client, "initialize", {}, label="df-lease-v")).status_code == 502
    assert "p4ss-w0rd-typed" not in caplog.text
    assert TOKEN not in caplog.text and "inner-token" not in caplog.text


@pytest.mark.asyncio
async def test_desktop_resets_once_after_a_conversation_closes(bridge_module, tmp_path: Path):
    marker = tmp_path / "resets"
    command = (sys.executable, "-c", f"open({str(marker)!r}, 'a').write('x')")
    driver = FakeDriver()
    async with _client(bridge_module, driver, reset_command=command) as client:
        bridge = client.bridge  # type: ignore[attr-defined]

        # A label that never touched the desktop leaves it alone.
        await _rpc(client, "initialize", {}, label="df-probe")
        await client.delete("/mcp", headers={**AUTH, "x-cua-agent-session": "df-probe"})
        assert bridge._reset_task is None

        await _call(client, "list_windows", {}, label="df-a")
        await _call(client, "get_desktop_state", {}, label="df-a-v")
        await client.delete("/mcp", headers={**AUTH, "x-cua-agent-session": "df-a"})
        assert bridge._reset_task is None  # the viewer label is still open
        await client.delete("/mcp", headers={**AUTH, "x-cua-agent-session": "df-a-v"})
        # The next conversation waits for the reset instead of seeing the old state.
        await _call(client, "list_windows", {}, label="df-b")
        assert marker.read_text() == "x"

        # A caller that vanished without DELETE is closed by the idle reaper.
        bridge._sessions["df-b"].last_used = time.monotonic() - bridge._settings.idle_seconds - 1
        await bridge.reap_idle()
        assert "df-b" not in bridge._sessions
        await bridge._reset_task
        assert marker.read_text() == "xx"


@pytest.mark.asyncio
@pytest.mark.parametrize("missed", ["df-old", "df-old-v"])
async def test_missed_close_holds_desktop_until_idle_cleanup_and_reset(bridge_module, tmp_path: Path, missed: str):
    marker = tmp_path / "reset"
    command = (sys.executable, "-c", f"open({str(marker)!r}, 'a').write('x')")
    driver = FakeDriver()
    async with _client(bridge_module, driver, reset_command=command) as client:
        bridge = client.bridge  # type: ignore[attr-defined]
        await _call(client, "list_windows", {}, label="df-old")
        await _call(client, "get_desktop_state", {}, label="df-old-v")
        closed = "df-old-v" if missed == "df-old" else "df-old"
        await client.delete("/mcp", headers={**AUTH, "x-cua-agent-session": closed})

        before = list(driver.methods)
        assert (await client.get("/health")).status_code == 200
        assert (await _rpc(client, "initialize", {}, label="df-new")).status_code == 503
        assert (await _rpc(client, "tools/call", {"name": "get_desktop_state"}, label="df-new-v")).status_code == 503
        assert driver.methods == before
        assert set(bridge._sessions) == {missed}
        assert bridge._reset_task is None

        bridge._sessions[missed].last_used = time.monotonic() - bridge._settings.idle_seconds - 1
        await bridge.reap_idle()
        await _call(client, "list_windows", {}, label="df-new")
        assert marker.read_text() == "x"
        assert set(bridge._sessions) == {"df-new"}


@pytest.mark.asyncio
async def test_idle_cleanup_preserves_a_viewer_refreshed_while_closing_the_agent(bridge_module, monkeypatch: pytest.MonkeyPatch):
    async with _client(bridge_module, FakeDriver()) as client:
        bridge = client.bridge  # type: ignore[attr-defined]
        await _call(client, "list_windows", {}, label="df-old")
        await _call(client, "get_desktop_state", {}, label="df-old-v")
        for session in bridge._sessions.values():
            session.last_used = time.monotonic() - bridge._settings.idle_seconds - 1

        upstream = bridge._sessions["df-old"].client
        close = upstream.aclose

        async def close_during_viewer_refresh():
            await close()
            await _call(client, "get_desktop_state", {}, label="df-old-v")

        monkeypatch.setattr(upstream, "aclose", close_during_viewer_refresh)
        await bridge.reap_idle()
        assert set(bridge._sessions) == {"df-old-v"}
        assert (await _rpc(client, "initialize", {}, label="df-new")).status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "nonzero", "launch"])
async def test_failed_reset_blocks_reuse_until_a_retry_succeeds(bridge_module, monkeypatch: pytest.MonkeyPatch, failure: str):
    driver = FakeDriver()
    failed = Mock(wait=AsyncMock(return_value=1))
    if failure == "timeout":
        failed.wait.side_effect = [TimeoutError(), -9]
    first_attempt = FileNotFoundError() if failure == "launch" else failed
    failed_retry = Mock(wait=AsyncMock(return_value=1))
    successful_retry = Mock(wait=AsyncMock(return_value=0))
    launch = AsyncMock(side_effect=[first_attempt, failed_retry, successful_retry])
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    async with _client(bridge_module, driver, reset_command=("reset",)) as client:
        bridge = client.bridge  # type: ignore[attr-defined]
        await _call(client, "list_windows", {}, label="df-old")
        before = list(driver.methods)
        await client.delete("/mcp", headers={**AUTH, "x-cua-agent-session": "df-old"})
        # The background reset can finish before the next request arrives.
        await bridge._reset_task
        launch.assert_awaited_once()
        refused = await _rpc(client, "initialize", {}, label="df-next")
        assert refused.status_code == 503
        if failure == "timeout":
            failed.kill.assert_called_once()
            assert failed.wait.await_count == 2
        if failure == "nonzero":
            failed.wait.assert_awaited_once()

        direct = await _rpc(client, "tools/call", {"name": "get_desktop_state"}, label="df-next-v")
        assert direct.status_code == 503
        assert driver.methods == before
        assert bridge._sessions == {}

        await _call(client, "list_windows", {}, label="df-next")
        assert launch.await_count == 3
        assert driver.methods.count("initialize") == 2


@pytest.mark.asyncio
async def test_closing_label_blocks_new_sessions_before_upstream_close_finishes(bridge_module, monkeypatch: pytest.MonkeyPatch):
    driver = FakeDriver()
    closing = asyncio.Event()
    release = asyncio.Event()
    launch = AsyncMock(side_effect=FileNotFoundError())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    async with _client(bridge_module, driver, reset_command=("reset",)) as client:
        await _call(client, "list_windows", {}, label="df-old")
        upstream = client.bridge._sessions["df-old"].client  # type: ignore[attr-defined]
        close = upstream.aclose

        async def paused_close():
            closing.set()
            await release.wait()
            await close()

        monkeypatch.setattr(upstream, "aclose", paused_close)
        deletion = asyncio.create_task(client.delete("/mcp", headers={**AUTH, "x-cua-agent-session": "df-old"}))
        try:
            async with asyncio.timeout(10):
                await closing.wait()
                refused = await _rpc(client, "tools/list", label="df-new")
            assert refused.status_code == 503
            launch.assert_awaited_once()
            assert driver.methods.count("initialize") == 1
        finally:
            release.set()
            await deletion


def test_desktop_reset_requires_an_application_pid(tmp_path: Path):
    script = tmp_path / "desktop-reset"
    script.write_bytes((BRIDGE_DIR / "desktop-reset").read_bytes())
    result = subprocess.run([require_script_bash(), script.name], cwd=tmp_path, env={**os.environ, "DESKTOP_STATE_DIR": "."}, check=False)
    assert result.returncode == 1


@pytest.mark.asyncio
async def test_cua_remote_backend_drives_the_bridge(bridge_module):
    driver = FakeDriver()
    app = bridge_module.create_app(_settings(bridge_module), transport=httpx.MockTransport(driver))
    backend = CuaRemoteBackend(
        base_url="http://bridge:3211",
        token=TOKEN,
        timeout_seconds=5.0,
        session_label="df-lease9",
        transport=httpx.ASGITransport(app=app),
    )
    await backend.open()
    assert backend.capabilities.stream is True and backend.capabilities.human_input is True

    windows = await backend.observe(ObserveRequest(window_id=None, query=None, since_latest=False, include_screenshot=False, max_elements=50, max_image_dimension=1024))
    assert "window_id=7" in windows.text
    observed = await backend.observe(ObserveRequest(window_id=7, query="Search", since_latest=True, include_screenshot=True, max_elements=50, max_image_dimension=1024))
    assert observed.backend_ref == "s00000001" and observed.element_count == 1

    outcome = await backend.act(ActionRequest(kind="type", window_id=7, backend_ref=observed.backend_ref, element_index=3, text="hello"))
    assert outcome.effect == "unverifiable"
    assert [name for name, _arguments in driver.calls[-2:]] == ["click", "type_text"]
    assert driver.calls[-1][1] == {"text": "hello", "pid": 42, "window_id": 7, "delivery_mode": "foreground"}

    frame = await backend.capture_frame()
    assert (frame.width, frame.height) == (1280, 800)
    await backend.dispatch_human_input(HumanInputEvent(kind="key", key="enter"))
    assert driver.calls[-1] == ("press_key", {"scope": "desktop", "key": "enter", "modifiers": [], "delivery_mode": "foreground"})

    driver.tool_errors.add("press_key")
    with pytest.raises(ComputerError) as refused:
        await backend.act(ActionRequest(kind="key", window_id=7, backend_ref=None, key="a"))
    assert refused.value.code is not ComputerErrorCode.BACKEND_UNAVAILABLE

    bridge = app.state.bridge
    assert set(bridge._sessions) == {"df-lease9", "df-lease9-v"}
    await backend.close()
    assert bridge._sessions == {}
    await bridge.aclose()

    wrong = CuaRemoteBackend(base_url="http://bridge:3211", token="w" * 40, timeout_seconds=5.0, session_label="df-x", transport=httpx.ASGITransport(app=app))
    with pytest.raises(ComputerError) as denied:
        await wrong.open()
    assert denied.value.code is ComputerErrorCode.BACKEND_UNAVAILABLE


def test_image_pins_the_same_driver_as_the_installer_and_stays_mit_only():
    requirements = (BRIDGE_DIR / "requirements.txt").read_text()
    assert f"cua-driver=={PINNED_CUA_DRIVER_VERSION}" in requirements
    assert f"cua-driver=={PINNED_CUA_DRIVER_VERSION}" in (BRIDGE_DIR / "requirements.in").read_text()
    for platform_key in (("linux", "x86_64"), ("linux", "aarch64")):
        assert f"sha256:{PINNED_WHEELS[platform_key].sha256}" in requirements
    # Every requirement line carries a hash, so pip's --require-hashes holds.
    pins = [line for line in requirements.splitlines() if line and not line.startswith((" ", "#"))]
    assert pins and all("==" in line and line.rstrip().endswith("\\") for line in pins)

    dockerfile = (BRIDGE_DIR / "Dockerfile").read_text()
    assert "--require-hashes" in dockerfile
    assert "USER 1000:1000" in dockerfile
    shipped = "\n".join(path.read_text() for path in BRIDGE_DIR.iterdir() if path.is_file() and path.suffix != ".md").lower()
    for forbidden in ("spacesd", "cua-relay", "cua-perception", "cua-som", "omniparser", "cua-sandbox"):
        assert forbidden not in shipped


def test_compose_overlay_keeps_the_desktop_unprivileged_and_unpublished():
    overlay = yaml.safe_load((REPO_ROOT / "docker" / "docker-compose.desktop-bridge.yaml").read_text())
    assert list(overlay["services"]) == ["desktop-bridge"]
    service = overlay["services"]["desktop-bridge"]
    # Only the Compose network reaches the bridge; a published port would expose desktop control.
    assert "ports" not in service
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert service["build"]["context"] == "./desktop-bridge"
    # The token has no default: Compose refuses to start the desktop without one.
    assert service["environment"]["CUA_ENV_TOKEN"].startswith("${CUA_ENV_TOKEN:?")
