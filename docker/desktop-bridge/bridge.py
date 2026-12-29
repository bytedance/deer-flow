"""DeerFlow desktop bridge: the ``remote_cua`` call surface on top of MIT ``cua-driver``.

``cua-driver serve`` speaks MCP over HTTP on loopback only, ties a session's
snapshots to one TCP connection, and exposes far more tools than DeerFlow
uses. This bridge is the only listener on the container network and closes
those gaps:

* ``GET /health`` and ``DELETE /mcp``, which the driver answers with 405.
* One persistent upstream connection per ``x-cua-agent-session`` label, so an
  element token survives the pause between an observation and the action.
* Only the eight tools DeerFlow calls, with only the arguments it sends.
* ``delivery_mode: "foreground"`` on every action; a dedicated desktop has no
  user whose focus must be preserved, and background delivery refuses most
  keyboard and pixel input under Xvfb.
* ``type_text`` by element token becomes a click on the element followed by
  real key events, because the accessibility text route reports success in
  browsers without changing the field.

The module is written from DeerFlow's own client (``CuaRemoteBackend``). It
never logs tool arguments or results: they carry typed text and secrets.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import shlex
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

logger = logging.getLogger("desktop_bridge")

PROTOCOL_VERSION = "2025-03-26"
MIN_TOKEN_CHARS = 32
MAX_REQUEST_BYTES = 1024 * 1024
MAX_SNAPSHOTS_PER_SESSION = 64
SESSION_HEADER = "x-cua-agent-session"
DEFAULT_LABEL = "default"
_LABEL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SNAPSHOT_TEXT_RE = re.compile(r"\bsnapshot_id=([A-Za-z0-9_-]+)")

# Tool name -> the argument keys DeerFlow's driver calls send. Anything else is
# refused, which keeps driver features such as ``screenshot_out_file`` (a file
# write) and ``session`` (another caller's snapshots) out of reach.
ALLOWED_ARGUMENTS: Mapping[str, frozenset[str]] = {
    "list_windows": frozenset(),
    "get_window_state": frozenset({"pid", "window_id", "tree_format", "include_accessibility_tree", "include_screenshot", "max_elements", "query", "since", "max_image_dimension"}),
    "get_desktop_state": frozenset({"max_image_dimension"}),
    "click": frozenset({"element_token", "pid", "window_id", "scope", "x", "y", "button", "count"}),
    "type_text": frozenset({"text", "element_token", "pid", "window_id", "scope"}),
    "press_key": frozenset({"key", "modifiers", "pid", "window_id", "scope"}),
    "scroll": frozenset({"element_token", "pid", "window_id", "scope", "x", "y", "direction", "by", "amount"}),
    "drag": frozenset({"pid", "window_id", "from_x", "from_y", "to_x", "to_y"}),
}
ACTION_TOOLS = frozenset({"click", "type_text", "press_key", "scroll", "drag"})
READ_TOOLS = frozenset(ALLOWED_ARGUMENTS) - ACTION_TOOLS

TOKEN_TYPE_CLICK_THEN_TYPE = "click_then_type"
TOKEN_TYPE_PASSTHROUGH = "passthrough"


class BridgeConfigError(ValueError):
    """The environment does not describe a bridge that is safe to start."""


class UpstreamError(Exception):
    """The driver could not be reached or answered outside the protocol."""


class ResetError(Exception):
    """The desktop still holds state from the previous conversation."""


@dataclass(frozen=True)
class BridgeSettings:
    token: str = field(repr=False)
    upstream_url: str = "http://127.0.0.1:7777"
    upstream_token: str = field(default="", repr=False)
    upstream_timeout_seconds: float = 120.0
    token_type_mode: str = TOKEN_TYPE_CLICK_THEN_TYPE
    idle_seconds: float = 4500.0
    reset_command: tuple[str, ...] = ()
    reset_timeout_seconds: float = 30.0

    def __post_init__(self) -> None:
        if len(self.token) < MIN_TOKEN_CHARS:
            raise BridgeConfigError(f"The bridge token must be at least {MIN_TOKEN_CHARS} characters; set DESKTOP_BRIDGE_TOKEN (or CUA_ENV_TOKEN).")
        if self.token_type_mode not in (TOKEN_TYPE_CLICK_THEN_TYPE, TOKEN_TYPE_PASSTHROUGH):
            raise BridgeConfigError(f"DESKTOP_BRIDGE_TOKEN_TYPE must be {TOKEN_TYPE_CLICK_THEN_TYPE} or {TOKEN_TYPE_PASSTHROUGH}.")
        if self.idle_seconds <= 0 or self.upstream_timeout_seconds <= 0 or self.reset_timeout_seconds <= 0:
            raise BridgeConfigError("Bridge timeouts must be positive.")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> BridgeSettings:
        source = os.environ if env is None else env

        def number(name: str, default: float) -> float:
            raw = source.get(name, "").strip()
            if not raw:
                return default
            try:
                return float(raw)
            except ValueError:
                raise BridgeConfigError(f"{name} must be a number.") from None

        return cls(
            token=source.get("DESKTOP_BRIDGE_TOKEN") or source.get("CUA_ENV_TOKEN") or "",
            upstream_url=f"http://127.0.0.1:{source.get('DESKTOP_DRIVER_PORT', '7777').strip() or '7777'}",
            upstream_token=source.get("DESKTOP_DRIVER_TOKEN", ""),
            upstream_timeout_seconds=number("DESKTOP_BRIDGE_UPSTREAM_TIMEOUT_SECONDS", 120.0),
            token_type_mode=source.get("DESKTOP_BRIDGE_TOKEN_TYPE", "").strip() or TOKEN_TYPE_CLICK_THEN_TYPE,
            idle_seconds=number("DESKTOP_BRIDGE_IDLE_SECONDS", 4500.0),
            reset_command=tuple(shlex.split(source.get("DESKTOP_BRIDGE_RESET_COMMAND", ""))),
            reset_timeout_seconds=number("DESKTOP_BRIDGE_RESET_TIMEOUT_SECONDS", 30.0),
        )


class _Session:
    """One caller label: one upstream connection, hence one driver session."""

    def __init__(self, label: str, client: httpx.AsyncClient) -> None:
        self.label = label
        self.client = client
        self.lock = asyncio.Lock()
        self.mcp_session_id: str | None = None
        self.initialize_result: dict[str, Any] | None = None
        self.snapshots: OrderedDict[str, tuple[int, int]] = OrderedDict()
        self.last_used = time.monotonic()
        self.touched_desktop = False
        self._rpc_id = 0

    def next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _rpc_result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _parse_upstream_body(response: httpx.Response, request_id: int) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "").lower()
    try:
        if content_type.startswith("text/event-stream"):
            data: list[str] = []
            # An SSE event ends at a blank line. Also accept a final reply at EOF.
            for line in re.split(r"\r\n?|\n", response.text.removeprefix("\ufeff")) + [""]:
                if line:
                    field, _, value = line.partition(":")
                    if field == "data":
                        data.append(value.removeprefix(" "))
                    continue
                payload_text = "\n".join(data)
                data.clear()
                if not payload_text:
                    continue
                candidate = json.loads(payload_text)
                if _is_matching_response(candidate, request_id):
                    return candidate
            raise UpstreamError("no matching event")
        payload = response.json()
    except ValueError:
        raise UpstreamError("undecodable body") from None
    if not isinstance(payload, dict):
        raise UpstreamError("unexpected body")
    return payload


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_matching_response(candidate: Any, request_id: int) -> bool:
    return isinstance(candidate, dict) and _is_int(candidate.get("id")) and candidate["id"] == request_id and "method" not in candidate and ("result" in candidate or "error" in candidate)


class Bridge:
    def __init__(self, settings: BridgeSettings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport
        self._sessions: dict[str, _Session] = {}
        self._sessions_lock = asyncio.Lock()
        self._reset_task: asyncio.Task[bool] | None = None
        self._reset_pending = False
        self._tools: list[dict[str, Any]] | None = None

    # -- upstream plumbing -------------------------------------------------

    def _build_client(self) -> httpx.AsyncClient:
        headers = {"authorization": f"Bearer {self._settings.upstream_token}"} if self._settings.upstream_token else {}
        return httpx.AsyncClient(
            base_url=self._settings.upstream_url,
            headers=headers,
            timeout=httpx.Timeout(self._settings.upstream_timeout_seconds, pool=None),
            # The driver keeps a session's snapshots on its TCP connection, so
            # the connection must outlive the idle gaps between calls.
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1, keepalive_expiry=None),
            transport=self._transport,
            trust_env=False,
            follow_redirects=False,
        )

    async def _session(self, label: str) -> _Session | None:
        async with self._sessions_lock:
            # Consume even a completed reset before allocating any new label.
            # Keep the desktop dirty on failure so the next request retries.
            if not self._sessions and self._reset_pending:
                ready = await asyncio.shield(self._start_reset())
                self._reset_task = None
                if not ready:
                    raise ResetError
                self._reset_pending = False
            session = self._sessions.get(label)
            if session is None:
                # CuaRemoteBackend uses the lease label and that label + "-v"
                # for its viewer. Both must close or expire before a new lease.
                lease = label.removesuffix("-v")
                if any(active.removesuffix("-v") != lease for active in self._sessions):
                    return None
                session = _Session(label, self._build_client())
                self._sessions[label] = session
            session.last_used = time.monotonic()
            return session

    async def _post(self, session: _Session, method: str, params: dict[str, Any] | None, *, notification: bool = False) -> dict[str, Any] | None:
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        request_id = 0
        if not notification:
            request_id = session.next_id()
            body["id"] = request_id
        if params is not None:
            body["params"] = params
        headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
        if session.mcp_session_id:
            headers["mcp-session-id"] = session.mcp_session_id
        try:
            response = await session.client.post("/mcp", content=json.dumps(body), headers=headers)
        except httpx.HTTPError as exc:
            raise UpstreamError(type(exc).__name__) from None
        returned = response.headers.get("mcp-session-id")
        if returned:
            session.mcp_session_id = returned
        if response.status_code >= 300:
            raise UpstreamError(f"HTTP {response.status_code}")
        if notification:
            return None
        return _parse_upstream_body(response, request_id)

    async def _handshake(self, session: _Session) -> dict[str, Any]:
        if session.initialize_result is not None:
            return session.initialize_result
        payload = await self._post(
            session,
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "deerflow-desktop-bridge", "version": "1"}},
        )
        result = payload.get("result") if payload else None
        if not isinstance(result, dict):
            raise UpstreamError("initialize refused")
        await self._post(session, "notifications/initialized", None, notification=True)
        # Advertise only what the bridge forwards.
        session.initialize_result = {
            "protocolVersion": result.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "deerflow-desktop-bridge", "version": "1"},
        }
        return session.initialize_result

    async def _reconnect(self, session: _Session) -> None:
        """Drop the upstream connection; the driver forgets the old session with it."""
        with contextlib.suppress(Exception):
            await session.client.aclose()
        session.client = self._build_client()
        session.mcp_session_id = None
        session.initialize_result = None
        session.snapshots.clear()

    async def _upstream_call(self, session: _Session, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Run ``tools/call`` upstream and return the JSON-RPC payload.

        A read is retried once on a fresh connection. An action is never
        retried: the first attempt may already have reached the desktop.
        """
        attempts = 2 if name in READ_TOOLS else 1
        for attempt in range(attempts):
            try:
                await self._handshake(session)
                payload = await self._post(session, "tools/call", {"name": name, "arguments": arguments})
            except UpstreamError as exc:
                logger.warning("driver call %s failed: %s", name, exc)
                await self._reconnect(session)
                if attempt + 1 == attempts:
                    raise
                continue
            assert payload is not None
            return payload
        raise UpstreamError("unreachable")

    # -- request handling --------------------------------------------------

    def _remember_snapshot(self, session: _Session, arguments: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        pid, window_id = arguments.get("pid"), arguments.get("window_id")
        result = payload.get("result")
        if not (_is_int(pid) and _is_int(window_id) and isinstance(result, Mapping)) or result.get("isError") is True:
            return
        snapshot_id: Any = None
        structured = result.get("structuredContent")
        if isinstance(structured, Mapping):
            snapshot_id = structured.get("snapshot_id")
        if not isinstance(snapshot_id, str) or not snapshot_id:
            for block in result.get("content") or []:
                if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    match = _SNAPSHOT_TEXT_RE.search(block["text"])
                    if match:
                        snapshot_id = match.group(1)
                        break
        if isinstance(snapshot_id, str) and snapshot_id:
            session.snapshots[snapshot_id] = (pid, window_id)
            session.snapshots.move_to_end(snapshot_id)
            while len(session.snapshots) > MAX_SNAPSHOTS_PER_SESSION:
                session.snapshots.popitem(last=False)

    async def _call_tool(self, session: _Session, request_id: Any, params: Any) -> dict[str, Any]:
        if not isinstance(params, Mapping):
            return _rpc_error(request_id, -32602, "params must be an object")
        name = params.get("name")
        allowed = ALLOWED_ARGUMENTS.get(name) if isinstance(name, str) else None
        if allowed is None:
            return _rpc_error(request_id, -32601, "tool not available")
        raw_arguments = params.get("arguments", {})
        if not isinstance(raw_arguments, Mapping):
            return _rpc_error(request_id, -32602, "arguments must be an object")
        unknown = sorted(str(key) for key in raw_arguments if key not in allowed)
        if unknown:
            return _rpc_error(request_id, -32602, f"unsupported argument(s) for {name}: {', '.join(unknown)}")
        arguments = dict(raw_arguments)

        async with session.lock:
            session.touched_desktop = True
            if name in ACTION_TOOLS:
                arguments["delivery_mode"] = "foreground"
            if name == "type_text" and self._settings.token_type_mode == TOKEN_TYPE_CLICK_THEN_TYPE:
                token = arguments.get("element_token")
                target = session.snapshots.get(token.rsplit(":", 1)[0]) if isinstance(token, str) and ":" in token else None
                if target is not None:
                    focus = await self._upstream_call(session, "click", {"element_token": token, "button": "left", "delivery_mode": "foreground"})
                    focus_result = focus.get("result")
                    if "error" in focus or not isinstance(focus_result, Mapping) or focus_result.get("isError") is True:
                        focus["id"] = request_id
                        return focus
                    arguments = {"text": arguments.get("text"), "pid": target[0], "window_id": target[1], "delivery_mode": "foreground"}
            payload = await self._upstream_call(session, name, arguments)
            if name == "get_window_state":
                self._remember_snapshot(session, arguments, payload)
        payload["id"] = request_id
        return payload

    async def _list_tools(self, session: _Session, request_id: Any) -> dict[str, Any]:
        if self._tools is None:
            async with session.lock:
                try:
                    await self._handshake(session)
                    payload = await self._post(session, "tools/list", None)
                except UpstreamError:
                    await self._reconnect(session)
                    raise
            listed = payload.get("result") if payload else None
            tools = listed.get("tools") if isinstance(listed, Mapping) else None
            if not isinstance(tools, list):
                raise UpstreamError("tools/list refused")
            # The driver paginates only past this bridge's eight tools in
            # practice; a missing tool surfaces as BACKEND_INCOMPATIBLE.
            self._tools = [tool for tool in tools if isinstance(tool, Mapping) and tool.get("name") in ALLOWED_ARGUMENTS]
        return _rpc_result(request_id, {"tools": self._tools})

    async def handle(self, label: str, body: Any) -> tuple[int, dict[str, Any] | None]:
        """Answer one JSON-RPC message. Returns an HTTP status and a payload."""
        if not isinstance(body, Mapping) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
            return 400, _rpc_error(None, -32600, "invalid request")
        method: str = body["method"]
        is_notification = "id" not in body
        request_id = body.get("id")
        if is_notification:
            return 202, None

        try:
            session = await self._session(label)
        except ResetError:
            return 503, _rpc_error(request_id, -32002, "desktop reset failed")
        if session is None:
            return 503, _rpc_error(request_id, -32000, "desktop in use")
        try:
            if method == "initialize":
                async with session.lock:
                    try:
                        result = await self._handshake(session)
                    except UpstreamError:
                        await self._reconnect(session)
                        raise
                return 200, _rpc_result(request_id, result)
            if method == "ping":
                return 200, _rpc_result(request_id, {})
            if method == "tools/list":
                return 200, await self._list_tools(session, request_id)
            if method == "tools/call":
                return 200, await self._call_tool(session, request_id, body.get("params"))
        except UpstreamError:
            return 502, _rpc_error(request_id, -32001, "desktop driver unavailable")
        return 200, _rpc_error(request_id, -32601, "method not available")

    # -- lifecycle ---------------------------------------------------------

    async def close_label(self, label: str, *, idle_before: float | None = None) -> None:
        async with self._sessions_lock:
            session = self._sessions.get(label)
            if session is None:
                return
            # A viewer can refresh while the reaper closes the agent connection.
            if idle_before is not None and (session.last_used >= idle_before or session.lock.locked()):
                return
            # Drain in-flight calls and publish the reset under the same lock
            # that admits new labels. Agent and viewer can close in either order.
            async with session.lock:
                del self._sessions[label]
                if session.touched_desktop and self._settings.reset_command:
                    self._reset_pending = True
                if not self._sessions and self._reset_pending:
                    self._start_reset()
        if idle_before is not None:
            logger.info("closing an idle session")
        with contextlib.suppress(Exception):
            await session.client.aclose()

    def _start_reset(self) -> asyncio.Task[bool]:
        if self._reset_task is None:
            self._reset_task = asyncio.create_task(self._run_reset())
        return self._reset_task

    async def _run_reset(self) -> bool:
        try:
            process = await asyncio.create_subprocess_exec(*self._settings.reset_command, stdin=asyncio.subprocess.DEVNULL)
            try:
                async with asyncio.timeout(self._settings.reset_timeout_seconds):
                    code = await process.wait()
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
                logger.warning("desktop reset timed out")
                return False
            if code != 0:
                logger.warning("desktop reset exited with status %d", code)
                return False
            return True
        except (OSError, ValueError) as exc:
            logger.warning("desktop reset could not start: %s", type(exc).__name__)
            return False

    async def reap_idle(self) -> None:
        """Close labels whose caller went away without ``DELETE /mcp``."""
        deadline = time.monotonic() - self._settings.idle_seconds
        async with self._sessions_lock:
            labels = list(self._sessions)
        for label in labels:
            await self.close_label(label, idle_before=deadline)

    async def driver_reachable(self) -> bool:
        try:
            async with httpx.AsyncClient(base_url=self._settings.upstream_url, transport=self._transport, timeout=3.0, trust_env=False) as probe:
                await probe.get("/mcp")
        except httpx.HTTPError:
            return False
        return True

    async def aclose(self) -> None:
        async with self._sessions_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            with contextlib.suppress(Exception):
                await session.client.aclose()
        if self._reset_task is not None:
            with contextlib.suppress(Exception):
                await self._reset_task


def create_app(settings: BridgeSettings, *, transport: httpx.AsyncBaseTransport | None = None) -> Starlette:
    bridge = Bridge(settings, transport=transport)
    expected = f"Bearer {settings.token}".encode()

    def authorized(request: Request) -> bool:
        return secrets.compare_digest(request.headers.get("authorization", "").encode(), expected)

    def label_of(request: Request) -> str | None:
        label = request.headers.get(SESSION_HEADER, DEFAULT_LABEL)
        return label if _LABEL_RE.fullmatch(label) else None

    async def health(_request: Request) -> Response:
        return JSONResponse({"status": "ok"}) if await bridge.driver_reachable() else JSONResponse({"status": "driver unavailable"}, status_code=503)

    async def mcp_post(request: Request) -> Response:
        if not authorized(request):
            return Response(status_code=401)
        label = label_of(request)
        if label is None:
            return Response(status_code=400)
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_REQUEST_BYTES:
                return Response(status_code=413)
        try:
            body = json.loads(raw)
        except ValueError:
            return JSONResponse(_rpc_error(None, -32700, "parse error"), status_code=400)
        status, payload = await bridge.handle(label, body)
        return Response(status_code=status) if payload is None else JSONResponse(payload, status_code=status)

    async def mcp_delete(request: Request) -> Response:
        if not authorized(request):
            return Response(status_code=401)
        label = label_of(request)
        if label is None:
            return Response(status_code=400)
        await bridge.close_label(label)
        return Response(status_code=204)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        async def reaper() -> None:
            while True:
                await asyncio.sleep(min(60.0, settings.idle_seconds))
                await bridge.reap_idle()

        task = asyncio.get_running_loop().create_task(reaper())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await bridge.aclose()

    app = Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/mcp", mcp_post, methods=["POST"]),
            Route("/mcp", mcp_delete, methods=["DELETE"]),
        ],
        lifespan=lifespan,
    )
    app.state.bridge = bridge
    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = BridgeSettings.from_env()
    except BridgeConfigError as exc:
        raise SystemExit(f"desktop bridge: {exc}") from None
    uvicorn.run(
        create_app(settings),
        host=os.environ.get("DESKTOP_BRIDGE_HOST", "0.0.0.0"),
        port=int(os.environ.get("DESKTOP_BRIDGE_PORT", "3211")),
        access_log=False,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
