"""Shared Cua driver tool mapping, error normalization, and observation parsing."""

from __future__ import annotations

import json
import re
import struct
from abc import abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from deerflow.computer.backend import (
    ActionOutcome,
    ActionRequest,
    ComputerBackend,
    Frame,
    HumanInputEvent,
    Observation,
    ObserveRequest,
)
from deerflow.computer.errors import ComputerError, ComputerErrorCode

ALLOWED_DRIVER_TOOLS = frozenset(
    {
        "list_windows",
        "get_window_state",
        "get_desktop_state",
        "click",
        "type_text",
        "press_key",
        "scroll",
        "drag",
    }
)
REQUIRED_DRIVER_TOOLS = ALLOWED_DRIVER_TOOLS - {"get_desktop_state"}

_VALID_EFFECTS = frozenset({"confirmed", "partial", "unverifiable", "suspected_noop", "none", "unknown"})
_WINDOW_NOT_FOUND_CODES = frozenset(
    {
        "window_id_not_found",
        "window_target_not_found",
        "ambiguous_window_target",
        "window_owner_pid_mismatch",
    }
)
_PERMISSION_DENIED_CODES = frozenset(
    {
        "permission_denied",
        "bounded_resource_outside_manifest",
        "authorization_suspended",
        "security_prompt_protected",
    }
)
_ELEMENT_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?\[\d+\]", re.M)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MAX_WINDOWS = 100
_MAX_TITLE_CHARS = 120
MAX_FRAME_BYTES = 8 * 1024 * 1024
_WINDOW_STATE_STRUCTURED_KEYS = frozenset(
    {
        "tree_markdown",
        "tree_diff",
        "snapshot_id",
        "since_status",
        "returned_element_count",
        "screenshot_width",
        "screenshot_height",
    }
)
_ACTION_STRUCTURED_KEYS = frozenset({"effect", "status", "action", "code", "refusal", "error"})


@dataclass(frozen=True)
class DriverCallResult:
    text: str
    images: tuple[Frame, ...]
    structured: Mapping[str, Any]
    is_error: bool
    error_code: str | None = None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _effective_structured(
    result: DriverCallResult,
    *,
    expected_keys: frozenset[str],
) -> Mapping[str, Any]:
    if result.structured:
        return result.structured
    text = result.text.strip()
    if not text or not text.startswith("{"):
        return result.structured
    try:
        parsed = json.loads(text)
    except ValueError:
        return result.structured
    if isinstance(parsed, Mapping) and any(key in parsed for key in expected_keys):
        return parsed
    return result.structured


def extract_windows_list(result: DriverCallResult) -> list[Any] | None:
    """Extract window records from structuredContent or MCP 2025-03-26 JSON text."""
    windows = result.structured.get("windows")
    if isinstance(windows, list):
        return windows
    text = result.text.strip()
    if not text or text[0] not in "{[":
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if isinstance(parsed, Mapping):
        parsed_windows = parsed.get("windows")
        return parsed_windows if isinstance(parsed_windows, list) else None
    if isinstance(parsed, list) and all(isinstance(entry, Mapping) for entry in parsed):
        return parsed
    return None


def _extract_mapping_error_code(mapping: Mapping[str, Any]) -> str | None:
    direct = _non_empty_str(mapping.get("code"))
    if direct is not None:
        return direct
    refusal = mapping.get("refusal")
    if isinstance(refusal, Mapping):
        refusal_code = _non_empty_str(refusal.get("code"))
        if refusal_code is not None:
            return refusal_code
    error = mapping.get("error")
    if isinstance(error, Mapping):
        error_code = _non_empty_str(error.get("code"))
        if error_code is not None:
            return error_code
    return None


def _is_refused(structured: Mapping[str, Any]) -> bool:
    for key in ("effect", "status"):
        value = structured.get(key)
        if isinstance(value, str) and value.lower() == "refused":
            return True
    action = structured.get("action")
    if isinstance(action, Mapping):
        for key in ("effect", "status"):
            value = action.get(key)
            if isinstance(value, str) and value.lower() == "refused":
                return True
    return False


def extract_upstream_error_code(result: DriverCallResult) -> str | None:
    """Extract the upstream error code from top-level and nested action/error/refusal fields."""
    direct = _non_empty_str(result.error_code)
    if direct is not None:
        return direct
    structured = _effective_structured(result, expected_keys=_ACTION_STRUCTURED_KEYS)
    top_code = _extract_mapping_error_code(structured)
    if top_code is not None:
        return top_code
    action = structured.get("action")
    if isinstance(action, Mapping):
        return _extract_mapping_error_code(action)
    return None


def map_driver_error_code(raw_code: str | None, *, is_action: bool) -> ComputerErrorCode:
    """Map an upstream driver error code to a fixed DeerFlow ComputerErrorCode."""
    if isinstance(raw_code, str) and raw_code:
        if raw_code.startswith("stale_"):
            return ComputerErrorCode.STALE_SNAPSHOT
        if raw_code == "screenshot_context_missing":
            return ComputerErrorCode.SCREENSHOT_REQUIRED
        if raw_code in _WINDOW_NOT_FOUND_CODES:
            return ComputerErrorCode.WINDOW_NOT_FOUND
        if raw_code in _PERMISSION_DENIED_CODES:
            return ComputerErrorCode.PERMISSION_DENIED
        if raw_code == "session_ended":
            return ComputerErrorCode.NO_SESSION
    return ComputerErrorCode.ACTION_REFUSED if is_action else ComputerErrorCode.BACKEND_ERROR


def enrich_frame_dimensions(frame: Frame, structured: Mapping[str, Any]) -> Frame:
    """Populate frame width/height from structured metadata or PNG IHDR header."""
    width = structured.get("screenshot_width")
    height = structured.get("screenshot_height")
    if _is_int(width) and _is_int(height):
        return Frame(data=frame.data, mime_type=frame.mime_type, width=int(width), height=int(height))
    if frame.width is not None and frame.height is not None:
        return frame
    if len(frame.data) >= 24 and frame.data[:8] == _PNG_SIGNATURE:
        png_width, png_height = struct.unpack(">II", frame.data[16:24])
        return Frame(data=frame.data, mime_type=frame.mime_type, width=png_width, height=png_height)
    return Frame(data=frame.data, mime_type=frame.mime_type, width=None, height=None)


class CuaDriverBackend(ComputerBackend):
    """Base class shared by remote and local Cua driver backends."""

    def __init__(self, *, stream_max_image_dimension: int = 1280) -> None:
        self._window_pids: dict[int, int] = {}
        self._stream_max_image_dimension = stream_max_image_dimension

    @abstractmethod
    async def _call(self, tool: str, arguments: dict[str, Any], *, viewer: bool = False) -> DriverCallResult: ...

    def _window_target_args(self, pid: int, window_id: int) -> dict[str, Any]:
        return {"pid": pid, "window_id": window_id}

    def _desktop_target_args(self) -> dict[str, Any]:
        return {"scope": "desktop"}

    async def _invoke(
        self,
        tool: str,
        arguments: dict[str, Any],
        *,
        viewer: bool = False,
        is_action: bool = False,
    ) -> DriverCallResult:
        if tool not in ALLOWED_DRIVER_TOOLS:
            raise ComputerError(ComputerErrorCode.INTERNAL)
        result = await self._call(tool, arguments, viewer=viewer)
        effective = _effective_structured(result, expected_keys=_ACTION_STRUCTURED_KEYS)
        if result.is_error or _is_refused(effective):
            code = extract_upstream_error_code(result)
            raise ComputerError(map_driver_error_code(code, is_action=is_action))
        return result

    def _update_window_pids(self, windows: list[Any]) -> list[str]:
        rendered: list[str] = []
        for entry in windows:
            if not isinstance(entry, Mapping):
                continue
            if entry.get("is_on_screen") is False:
                continue
            wid = entry.get("window_id")
            pid = entry.get("pid")
            if _is_int(wid) and _is_int(pid):
                self._window_pids[int(wid)] = int(pid)
            if len(rendered) >= _MAX_WINDOWS:
                continue
            app_name = str(entry.get("app_name") or "").replace('"', "'")
            title = str(entry.get("title") or "").replace('"', "'")[:_MAX_TITLE_CHARS]
            rendered.append(f'window_id={wid} pid={pid} app="{app_name}" title="{title}"')
        return rendered

    async def _list_windows_observation(self) -> Observation:
        result = await self._invoke("list_windows", {}, viewer=False, is_action=False)
        windows = extract_windows_list(result)
        if isinstance(windows, list):
            lines = self._update_window_pids(windows)
            return Observation(
                kind="windows",
                text="\n".join(lines),
                element_count=len(lines),
                truncated=False,
                frame=None,
                window_id=None,
                backend_ref=None,
            )
        text = result.text
        line_count = len([line for line in text.splitlines() if line.strip()])
        return Observation(
            kind="windows",
            text=text,
            element_count=line_count,
            truncated=False,
            frame=None,
            window_id=None,
            backend_ref=None,
        )

    async def _resolve_window_pid(self, window_id: int) -> int:
        pid = self._window_pids.get(window_id)
        if pid is not None:
            return pid
        await self._list_windows_observation()
        pid = self._window_pids.get(window_id)
        if pid is None:
            raise ComputerError(ComputerErrorCode.WINDOW_NOT_FOUND)
        return pid

    async def observe(self, request: ObserveRequest) -> Observation:
        if request.window_id is None:
            return await self._list_windows_observation()

        pid = await self._resolve_window_pid(request.window_id)
        arguments: dict[str, Any] = {
            **self._window_target_args(pid, request.window_id),
            "tree_format": "markdown",
            "include_accessibility_tree": True,
            "include_screenshot": request.include_screenshot,
            "max_elements": request.max_elements,
        }
        if request.query is not None:
            arguments["query"] = request.query
        if request.since_latest:
            arguments["since"] = "latest"
        if request.include_screenshot:
            arguments["max_image_dimension"] = request.max_image_dimension

        result = await self._invoke("get_window_state", arguments, viewer=False, is_action=False)
        structured = _effective_structured(result, expected_keys=_WINDOW_STATE_STRUCTURED_KEYS)
        raw_tree = structured.get("tree_markdown")
        raw_diff = structured.get("tree_diff")
        since_status = structured.get("since_status")
        has_since_status = isinstance(since_status, str) and bool(since_status)
        has_nonempty_tree = isinstance(raw_tree, str) and bool(raw_tree)
        has_nonempty_diff = isinstance(raw_diff, str) and bool(raw_diff)

        if request.since_latest and has_nonempty_diff:
            text = raw_diff
        elif has_nonempty_tree:
            text = raw_tree
        elif has_nonempty_diff:
            text = raw_diff
        elif "tree_markdown" in structured or "tree_diff" in structured or has_since_status:
            text = ""
        else:
            text = result.text

        if has_since_status:
            text = f"{text}\nsince_status: {since_status}" if text else f"since_status: {since_status}"

        raw_ref = structured.get("snapshot_id")
        backend_ref = raw_ref if isinstance(raw_ref, str) and raw_ref else None
        truncated = structured.get("truncated") is True
        raw_count = structured.get("returned_element_count")
        element_count = int(raw_count) if _is_int(raw_count) else len(_ELEMENT_LINE_RE.findall(text))
        frame = enrich_frame_dimensions(result.images[0], structured) if result.images else None

        return Observation(
            kind="window",
            text=text,
            element_count=element_count,
            truncated=truncated,
            frame=frame,
            window_id=request.window_id,
            backend_ref=backend_ref,
        )

    def _parse_effect(self, structured: Mapping[str, Any]) -> ActionOutcome:
        raw_effect = structured.get("effect")
        if not isinstance(raw_effect, str):
            action_obj = structured.get("action")
            if isinstance(action_obj, Mapping):
                raw_effect = action_obj.get("effect")
        normalized = raw_effect.lower() if isinstance(raw_effect, str) else ""
        if normalized not in _VALID_EFFECTS:
            normalized = "unverifiable"
        return ActionOutcome(effect=normalized)  # type: ignore[arg-type]

    async def act(self, request: ActionRequest) -> ActionOutcome:
        if request.kind == "click":
            if request.element_index is not None:
                token = f"{request.backend_ref}:{request.element_index}"
                result = await self._invoke("click", {"element_token": token, "button": request.button}, is_action=True)
            else:
                pid = await self._resolve_window_pid(request.window_id)
                result = await self._invoke(
                    "click",
                    {
                        **self._window_target_args(pid, request.window_id),
                        "x": request.x,
                        "y": request.y,
                        "button": request.button,
                        "count": request.count,
                    },
                    is_action=True,
                )
            return self._parse_effect(_effective_structured(result, expected_keys=_ACTION_STRUCTURED_KEYS))

        if request.kind == "type":
            if request.element_index is not None:
                token = f"{request.backend_ref}:{request.element_index}"
                result = await self._invoke("type_text", {"text": request.text, "element_token": token}, is_action=True)
            else:
                pid = await self._resolve_window_pid(request.window_id)
                result = await self._invoke(
                    "type_text",
                    {"text": request.text, **self._window_target_args(pid, request.window_id)},
                    is_action=True,
                )
            return self._parse_effect(_effective_structured(result, expected_keys=_ACTION_STRUCTURED_KEYS))

        if request.kind == "key":
            pid = await self._resolve_window_pid(request.window_id)
            result = await self._invoke(
                "press_key",
                {
                    "key": request.key,
                    "modifiers": list(request.modifiers),
                    **self._window_target_args(pid, request.window_id),
                },
                is_action=True,
            )
            return self._parse_effect(_effective_structured(result, expected_keys=_ACTION_STRUCTURED_KEYS))

        if request.kind == "scroll":
            args: dict[str, Any] = {
                "direction": request.direction,
                "by": "line",
                "amount": request.amount,
            }
            if request.element_index is not None:
                args["element_token"] = f"{request.backend_ref}:{request.element_index}"
            else:
                pid = await self._resolve_window_pid(request.window_id)
                args.update(self._window_target_args(pid, request.window_id))
                if request.x is not None and request.y is not None:
                    args["x"] = request.x
                    args["y"] = request.y
            result = await self._invoke("scroll", args, is_action=True)
            return self._parse_effect(_effective_structured(result, expected_keys=_ACTION_STRUCTURED_KEYS))

        if request.kind == "drag":
            pid = await self._resolve_window_pid(request.window_id)
            result = await self._invoke(
                "drag",
                {
                    **self._window_target_args(pid, request.window_id),
                    "from_x": request.x,
                    "from_y": request.y,
                    "to_x": request.to_x,
                    "to_y": request.to_y,
                },
                is_action=True,
            )
            return self._parse_effect(_effective_structured(result, expected_keys=_ACTION_STRUCTURED_KEYS))

        raise ComputerError(ComputerErrorCode.INTERNAL)

    async def capture_frame(self) -> Frame:
        result = await self._invoke(
            "get_desktop_state",
            {"max_image_dimension": self._stream_max_image_dimension},
            viewer=True,
            is_action=False,
        )
        if not result.images:
            raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
        frame = enrich_frame_dimensions(
            result.images[0],
            _effective_structured(result, expected_keys=_WINDOW_STATE_STRUCTURED_KEYS),
        )
        if len(frame.data) > MAX_FRAME_BYTES:
            raise ComputerError(ComputerErrorCode.BACKEND_ERROR)
        return frame

    async def dispatch_human_input(self, event: HumanInputEvent) -> None:
        desktop = self._desktop_target_args()
        if event.kind == "click":
            await self._invoke(
                "click",
                {**desktop, "x": event.x, "y": event.y, "button": event.button, "count": event.count},
                viewer=True,
                is_action=True,
            )
            return
        if event.kind == "scroll":
            await self._invoke(
                "scroll",
                {**desktop, "x": event.x, "y": event.y, "direction": event.direction, "by": "line", "amount": event.amount},
                viewer=True,
                is_action=True,
            )
            return
        if event.kind == "key":
            await self._invoke(
                "press_key",
                {**desktop, "key": event.key, "modifiers": list(event.modifiers)},
                viewer=True,
                is_action=True,
            )
            return
        if event.kind == "text":
            await self._invoke(
                "type_text",
                {**desktop, "text": event.text},
                viewer=True,
                is_action=True,
            )
            return
        raise ComputerError(ComputerErrorCode.INTERNAL)
