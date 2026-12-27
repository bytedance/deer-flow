"""Risk-separated native ``computer_*`` tools for DeerFlow Computer Use.

Data-handling invariants:
- Screen pixels, accessibility text, window titles, app names, and upstream snapshot ids
  never enter ``ToolMessage`` content or ``ThreadState``. Observations are kept in
  process-local session memory and injected transiently during model calls only.
- ``computer_type_secret`` takes only an operator-configured reference name. The secret
  value is read from the Gateway environment inside the tool call and handed straight to
  the backend, so it never appears in tool arguments, approval cards, guardrail input,
  ``ToolMessage`` content, checkpoints, traces, or logs. Exact occurrences of configured
  secret values are redacted from later accessibility-tree observations.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import unicodedata
from collections.abc import Callable
from typing import Annotated, Any, Literal

from langchain.tools import BaseTool, InjectedToolCallId, tool
from langchain_core.messages import ToolMessage
from pydantic import Field

from deerflow.agents.interaction_policy import resolve_run_interaction_policy
from deerflow.agents.middlewares.input_sanitization_middleware import neutralize_untrusted_tags
from deerflow.community.cua import create_computer_backend
from deerflow.community.cua.installer import CuaInstallError, install_cua_driver
from deerflow.community.cua.status import computer_setup_status as get_setup_status
from deerflow.community.cua.status import readiness_blockers
from deerflow.computer.backend import ActionRequest, ComputerBackend, ObserveRequest
from deerflow.computer.errors import ComputerError, ComputerErrorCode
from deerflow.computer.middleware import (
    COMPUTER_OBSERVATION_SNAPSHOT_ID_KEY,
    COMPUTER_TAKEOVER_BUILTIN_METADATA_KEY,
)
from deerflow.computer.policy import COMPUTER_TOOL_GROUP, local_driver_refusal, registration_blockers
from deerflow.computer.session import (
    ComputerLease,
    ComputerScope,
    StoredObservation,
    get_computer_session_manager,
    session_key_from_context,
)
from deerflow.config.computer_use_config import ComputerUseConfig, get_computer_use_config
from deerflow.tools.types import Runtime

logger = logging.getLogger(__name__)

MAX_FRAME_BYTES = 8 * 1024 * 1024

_LOCAL_REFUSAL_CODES = frozenset({"LOCAL_PRODUCTION", "LOCAL_MULTI_USER", "MULTI_PROCESS"})
MAX_TYPED_TEXT_CHARS = 2000
SECRET_REDACTION_MARKER = "[redacted secret]"
_ACTION_OUTCOME_UNKNOWN_MESSAGE = (
    "The desktop backend timed out or became unavailable while performing the action, "
    "so its outcome is unknown and it may have already been applied. "
    "Call computer_observe to inspect the current desktop state before deciding whether to retry."
)


def _create_backend(config: object, cfg: ComputerUseConfig, lease: ComputerLease) -> ComputerBackend:
    return create_computer_backend(cfg, lease, config=config)


def _error_json(err: ComputerError, *, outcome_unknown: bool = False) -> str:
    payload: dict[str, Any] = {"error": err.message, "code": err.code.value}
    if err.controller:
        payload["controller"] = err.controller
    if outcome_unknown:
        payload["outcome_unknown"] = True
    return json.dumps(payload)


def _internal_error_json() -> str:
    return _error_json(ComputerError(ComputerErrorCode.INTERNAL))


def _unknown_secret_ref_error(secret_ref: str) -> ComputerError:
    return ComputerError(ComputerErrorCode.SECRET_REF_UNKNOWN, f"Secret reference {secret_ref!r} is not configured.")


def _resolve_secret_value(cfg: ComputerUseConfig, secret_ref: str) -> str:
    """Return the current environment value for ``secret_ref``.

    Errors name only the reference: never the environment variable or the value.
    """
    env_name = cfg.secrets.get(secret_ref)
    if env_name is None:
        raise _unknown_secret_ref_error(secret_ref)
    value = os.environ.get(env_name)
    if not value:
        raise ComputerError(
            ComputerErrorCode.SECRET_UNAVAILABLE,
            f"Secret reference {secret_ref!r} has no value in the Gateway environment. Ask the operator to set it, or call computer_request_takeover.",
        )
    if len(value) > MAX_TYPED_TEXT_CHARS:
        raise ComputerError(
            ComputerErrorCode.SECRET_UNAVAILABLE,
            f"Secret reference {secret_ref!r} cannot be typed because its value exceeds {MAX_TYPED_TEXT_CHARS} characters.",
        )
    # A value loaded from a file often ends with a newline; typing it would press
    # Enter and submit the form early, so refuse every control character.
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise ComputerError(
            ComputerErrorCode.SECRET_UNAVAILABLE,
            f"Secret reference {secret_ref!r} cannot be typed because its value contains a control character such as a newline.",
        )
    return value


def redact_secret_values(text: str, cfg: ComputerUseConfig) -> str:
    """Replace exact occurrences of currently configured secret values in ``text``.

    Longer values are replaced first so a secret that contains another one is
    removed whole. Partial, escaped, or reformatted renderings are not matched.
    """
    if not text or not cfg.secrets:
        return text
    values = {value for env_name in cfg.secrets.values() if (value := os.environ.get(env_name))}
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, SECRET_REDACTION_MARKER)
    return text


def _check_not_subagent(runtime: Runtime) -> dict[str, Any]:
    context = getattr(runtime, "context", None) or {}
    if context.get("is_subagent"):
        raise ComputerError(ComputerErrorCode.SUBAGENT_FORBIDDEN)
    return context


def _check_interactive(runtime: Runtime) -> dict[str, Any]:
    context = _check_not_subagent(runtime)
    if not resolve_run_interaction_policy({"context": context}).allows_clarification:
        raise ComputerError(ComputerErrorCode.NON_INTERACTIVE)
    return context


def build_computer_tools(
    config: object,
    *,
    accepts_images: bool,
    groups: list[str] | None,
) -> list[BaseTool]:
    """Build the enabled ``computer_*`` tools for an interactive lead agent assembly."""
    cfg = get_computer_use_config(config)
    if cfg is None:
        return []
    if groups is not None and COMPUTER_TOOL_GROUP not in groups:
        return []

    @tool("computer_setup_status", parse_docstring=True)
    async def computer_setup_status_tool(runtime: Runtime) -> str:
        """Inspect Computer Use configuration, readiness blockers, driver status, and active session metadata. Call computer tools one at a time."""
        try:
            _check_not_subagent(runtime)
            status = await asyncio.to_thread(get_setup_status, config)
            session_info: dict[str, Any] = {
                "active": False,
                "controller": None,
                "lease_expires_in_seconds": None,
            }
            try:
                key = session_key_from_context(runtime)
                manager = get_computer_session_manager()
                session = manager.peek(key)
                if session is not None:
                    remaining = max(0, int(session.lease.expires_at - manager._clock()))
                    session_info = {
                        "active": True,
                        "controller": session.controller.state.value,
                        "lease_expires_in_seconds": remaining,
                    }
            except ComputerError:
                pass

            install_block: dict[str, Any]
            if status.install_allowed:
                install_block = {"allowed": True, "tool": "computer_install"}
            else:
                install_block = {"allowed": False, "reason": status.install_refusal}

            return json.dumps(
                {
                    "enabled": status.enabled,
                    "backend": status.backend,
                    "installed": status.installed,
                    "ready": status.ready,
                    "blockers": [{"code": b.code, "message": b.message} for b in status.blockers],
                    "driver": {
                        "version": status.driver_version,
                        "pinned_version": status.pinned_driver_version,
                    },
                    "install": install_block,
                    "permissions": dict(status.permissions),
                    "session": session_info,
                }
            )
        except ComputerError as err:
            return _error_json(err)
        except Exception:
            logger.exception("computer_setup_status failed unexpectedly")
            return _internal_error_json()

    if registration_blockers(config):
        return [computer_setup_status_tool]

    @tool("computer_session_start", parse_docstring=True)
    async def computer_session_start_tool(
        runtime: Runtime,
        backend: Literal["remote_cua", "local_cua_driver"] | None = None,
        scope: Literal["full", "observe_only"] = "full",
        ttl_minutes: Annotated[int | None, Field(ge=1, le=60)] = None,
    ) -> str:
        """Start or renew a consent-leased desktop session for this conversation. Call computer tools one at a time.

        Args:
            backend: Optional backend check; must match the configured backend when provided.
            scope: Lease scope, either full control or observe_only.
            ttl_minutes: Optional consent lease duration in minutes (1 to 60, clamped to max_ttl_minutes).
        """
        try:
            _check_interactive(runtime)
            key = session_key_from_context(runtime)
            if backend is not None and backend != cfg.backend:
                raise ComputerError(ComputerErrorCode.BACKEND_NOT_CONFIGURED)

            blockers = await asyncio.to_thread(readiness_blockers, config)
            if blockers:
                first_code = blockers[0].code
                if first_code in _LOCAL_REFUSAL_CODES:
                    raise ComputerError(ComputerErrorCode.LOCAL_BACKEND_REFUSED)
                if first_code == "LOCAL_DRIVER_NOT_INSTALLED":
                    raise ComputerError(ComputerErrorCode.DRIVER_NOT_INSTALLED)
                raise ComputerError(ComputerErrorCode.BACKEND_NOT_CONFIGURED)

            requested_minutes = ttl_minutes if ttl_minutes is not None else cfg.lease.default_ttl_minutes
            ttl_seconds = min(requested_minutes, cfg.lease.max_ttl_minutes) * 60
            expected_target_id: str | None = None
            if cfg.backend == "remote_cua" and cfg.remote.base_url is not None:
                from deerflow.community.cua.remote_backend import normalize_remote_target_id

                expected_target_id = normalize_remote_target_id(cfg.remote.base_url)
            elif cfg.backend == "local_cua_driver":
                expected_target_id = "local"
            manager = get_computer_session_manager()
            session, renewed = await manager.start(
                key,
                backend_factory=lambda lease: _create_backend(config, cfg, lease),
                backend_name=cfg.backend,
                scope=ComputerScope(scope),
                ttl_seconds=ttl_seconds,
                idle_timeout_seconds=cfg.idle_timeout_seconds,
                target_id=expected_target_id,
            )
            remaining_seconds = min(
                int(ttl_seconds),
                max(0, math.ceil(session.lease.expires_at - session.last_used)),
            )
            return json.dumps(
                {
                    "status": "renewed" if renewed else "started",
                    "backend": cfg.backend,
                    "scope": scope,
                    "lease_expires_in_seconds": remaining_seconds,
                    "human_takeover": bool(session.backend.capabilities.human_input),
                }
            )
        except ComputerError as err:
            return _error_json(err)
        except Exception:
            logger.exception("computer_session_start failed unexpectedly")
            return _internal_error_json()

    @tool("computer_observe", parse_docstring=True)
    async def computer_observe_tool(
        runtime: Runtime,
        tool_call_id: Annotated[str, InjectedToolCallId],
        window_id: int | None = None,
        query: Annotated[str | None, Field(max_length=200)] = None,
        since: Literal["latest"] | None = None,
        include_screenshot: bool = False,
    ) -> ToolMessage:
        """List windows or capture a window accessibility tree and optional screenshot. Call computer tools one at a time.

        Args:
            window_id: Target window id to observe; omit to list visible windows.
            query: Optional filter query for accessibility elements inside the window.
            since: Pass latest to request an incremental diff since the last window observation.
            include_screenshot: Request a screenshot for vision-capable models or pixel targeting.
        """
        try:
            _check_interactive(runtime)
            key = session_key_from_context(runtime)
            manager = get_computer_session_manager()
            session = manager.require(key, idle_timeout_seconds=cfg.idle_timeout_seconds)

            if window_id is None and (query is not None or since is not None or include_screenshot):
                raise ComputerError(ComputerErrorCode.INVALID_TARGET)

            with session.agent_turn():
                obs_epoch = session.controller.epoch
                want_frame = include_screenshot and accepts_images
                observation = await session.backend.observe(
                    ObserveRequest(
                        window_id=window_id,
                        query=query,
                        since_latest=since == "latest",
                        include_screenshot=want_frame,
                        max_elements=cfg.observation.max_elements,
                        max_image_dimension=cfg.observation.max_image_dimension,
                    )
                )
                # Redact before tag neutralization rewrites the text, so exact matches still hit.
                sanitized_text = neutralize_untrusted_tags(redact_secret_values(observation.text, cfg))
                truncated = observation.truncated
                if len(sanitized_text) > cfg.observation.max_text_chars:
                    sanitized_text = sanitized_text[: cfg.observation.max_text_chars]
                    truncated = True

                stored_frame = observation.frame
                if not include_screenshot:
                    screenshot_state = "not_requested"
                    stored_frame = None
                elif not accepts_images:
                    screenshot_state = "unavailable_model"
                    stored_frame = None
                elif stored_frame is None:
                    screenshot_state = "unavailable_backend"
                elif len(stored_frame.data) > MAX_FRAME_BYTES:
                    screenshot_state = "too_large"
                    stored_frame = None
                else:
                    screenshot_state = "attached"

                stored = StoredObservation(
                    tool_call_id=tool_call_id,
                    kind=observation.kind,
                    text=sanitized_text,
                    truncated=truncated,
                    frame=stored_frame,
                    window_id=observation.window_id,
                    backend_ref=observation.backend_ref,
                    epoch=obs_epoch,
                    created_at=manager._clock(),
                )
                manager.record_observation(key, session, stored)
                return ToolMessage(
                    content=json.dumps(
                        {
                            "snapshot_id": stored.snapshot_id,
                            "kind": stored.kind,
                            "window_id": stored.window_id,
                            "element_count": observation.element_count,
                            "elements_addressable": stored.kind == "window" and stored.backend_ref is not None,
                            "truncated": stored.truncated,
                            "screenshot": screenshot_state,
                        }
                    ),
                    tool_call_id=tool_call_id,
                    name="computer_observe",
                    additional_kwargs={COMPUTER_OBSERVATION_SNAPSHOT_ID_KEY: stored.snapshot_id},
                )
        except ComputerError as err:
            return ToolMessage(
                content=_error_json(err),
                tool_call_id=tool_call_id,
                name="computer_observe",
            )
        except Exception:
            logger.exception("computer_observe failed unexpectedly")
            return ToolMessage(
                content=_internal_error_json(),
                tool_call_id=tool_call_id,
                name="computer_observe",
            )

    async def _run_action(
        runtime: Runtime,
        snapshot_id: str,
        build_request: Callable[[StoredObservation], ActionRequest],
        *,
        sensitive: bool = False,
    ) -> str:
        def _log_unexpected(exc: Exception) -> None:
            # A sensitive request carries a resolved secret; an exception message or
            # traceback from the backend stack could echo it, so log the type only.
            if sensitive:
                logger.error("computer action failed unexpectedly: %s", type(exc).__name__)
            else:
                logger.exception("computer action failed unexpectedly")

        try:
            _check_interactive(runtime)
            key = session_key_from_context(runtime)
            manager = get_computer_session_manager()
            session = manager.require(key, idle_timeout_seconds=cfg.idle_timeout_seconds)
            if session.lease.scope is ComputerScope.OBSERVE_ONLY:
                raise ComputerError(ComputerErrorCode.SCOPE_DENIED)
            with session.agent_turn():
                snap = session.window_snapshot
                if snap is None or snapshot_id != snap.snapshot_id or snap.epoch != session.controller.epoch:
                    raise ComputerError(ComputerErrorCode.STALE_SNAPSHOT)
                action_req = build_request(snap)
                try:
                    outcome = await session.backend.act(action_req)
                except ComputerError as err:
                    if err.code is ComputerErrorCode.BACKEND_UNAVAILABLE:
                        session.controller.invalidate()
                        return _error_json(
                            ComputerError(ComputerErrorCode.BACKEND_UNAVAILABLE, _ACTION_OUTCOME_UNKNOWN_MESSAGE),
                            outcome_unknown=True,
                        )
                    raise
                except Exception as exc:
                    session.controller.invalidate()
                    _log_unexpected(exc)
                    return _error_json(
                        ComputerError(ComputerErrorCode.INTERNAL, _ACTION_OUTCOME_UNKNOWN_MESSAGE),
                        outcome_unknown=True,
                    )
                except BaseException:
                    session.controller.invalidate()
                    raise
                manager.touch(key, session)
                return json.dumps(
                    {
                        "status": "ok",
                        "effect": outcome.effect,
                        "snapshot_id": snapshot_id,
                    }
                )
        except ComputerError as err:
            return _error_json(err)
        except Exception as exc:
            _log_unexpected(exc)
            return _internal_error_json()

    @tool("computer_click", parse_docstring=True)
    async def computer_click_tool(
        runtime: Runtime,
        snapshot_id: str,
        element_index: Annotated[int | None, Field(ge=0)] = None,
        x: Annotated[float | None, Field(ge=0, allow_inf_nan=False)] = None,
        y: Annotated[float | None, Field(ge=0, allow_inf_nan=False)] = None,
        button: Literal["left", "right", "middle"] = "left",
        count: Annotated[int, Field(ge=1, le=3)] = 1,
    ) -> str:
        """Click a desktop UI element by element_index or screenshot pixel coordinates. Call computer tools one at a time.

        Args:
            snapshot_id: Snapshot id returned by the latest computer_observe window call.
            element_index: Element index [N] from the observed accessibility tree.
            x: Horizontal pixel coordinate from the window screenshot.
            y: Vertical pixel coordinate from the window screenshot.
            button: Mouse button to click (left, right, or middle).
            count: Number of clicks (1 to 3; pixel coordinates only when count > 1).
        """

        def _build(snap: StoredObservation) -> ActionRequest:
            has_element = element_index is not None
            has_any_xy = x is not None or y is not None
            has_both_xy = x is not None and y is not None
            if has_element == has_any_xy:
                raise ComputerError(ComputerErrorCode.INVALID_TARGET)
            if has_any_xy and not has_both_xy:
                raise ComputerError(ComputerErrorCode.INVALID_TARGET)
            if has_element and count > 1:
                raise ComputerError(ComputerErrorCode.INVALID_TARGET)
            if has_element and snap.backend_ref is None:
                raise ComputerError(ComputerErrorCode.ELEMENTS_UNAVAILABLE)
            if has_both_xy and snap.frame is None:
                raise ComputerError(ComputerErrorCode.SCREENSHOT_REQUIRED)
            assert snap.window_id is not None
            return ActionRequest(
                kind="click",
                window_id=snap.window_id,
                backend_ref=snap.backend_ref,
                element_index=element_index,
                x=x,
                y=y,
                button=button,
                count=count,
            )

        return await _run_action(runtime, snapshot_id, _build)

    @tool("computer_type", parse_docstring=True)
    async def computer_type_tool(
        runtime: Runtime,
        snapshot_id: str,
        text: Annotated[str, Field(min_length=1, max_length=MAX_TYPED_TEXT_CHARS)],
        element_index: Annotated[int | None, Field(ge=0)] = None,
    ) -> str:
        """Type text into the observed window or a specific element. Call computer tools one at a time. Never type passwords or other secrets; use computer_type_secret when it is available, otherwise call computer_request_takeover.

        Args:
            snapshot_id: Snapshot id returned by the latest computer_observe window call.
            text: Plain text to type into the window (never pass secrets).
            element_index: Optional element index [N] to target before typing.
        """

        def _build(snap: StoredObservation) -> ActionRequest:
            if element_index is not None and snap.backend_ref is None:
                raise ComputerError(ComputerErrorCode.ELEMENTS_UNAVAILABLE)
            assert snap.window_id is not None
            return ActionRequest(
                kind="type",
                window_id=snap.window_id,
                backend_ref=snap.backend_ref,
                element_index=element_index,
                text=text,
            )

        return await _run_action(runtime, snapshot_id, _build)

    @tool("computer_key", parse_docstring=True)
    async def computer_key_tool(
        runtime: Runtime,
        snapshot_id: str,
        key: Annotated[str, Field(min_length=1, max_length=32)],
        modifiers: list[Literal["cmd", "ctrl", "alt", "shift"]] = [],
    ) -> str:
        """Send a key press with optional modifiers to the observed window. Call computer tools one at a time.

        Args:
            snapshot_id: Snapshot id returned by the latest computer_observe window call.
            key: Key name to press.
            modifiers: Optional modifier keys (cmd, ctrl, alt, shift).
        """

        def _build(snap: StoredObservation) -> ActionRequest:
            assert snap.window_id is not None
            return ActionRequest(
                kind="key",
                window_id=snap.window_id,
                backend_ref=snap.backend_ref,
                key=key,
                modifiers=tuple(modifiers),
            )

        return await _run_action(runtime, snapshot_id, _build)

    @tool("computer_scroll", parse_docstring=True)
    async def computer_scroll_tool(
        runtime: Runtime,
        snapshot_id: str,
        direction: Literal["up", "down", "left", "right"],
        amount: Annotated[int, Field(ge=1, le=20)] = 3,
        element_index: Annotated[int | None, Field(ge=0)] = None,
        x: Annotated[float | None, Field(ge=0, allow_inf_nan=False)] = None,
        y: Annotated[float | None, Field(ge=0, allow_inf_nan=False)] = None,
    ) -> str:
        """Scroll the observed window, an element, or a screenshot pixel location. Call computer tools one at a time.

        Args:
            snapshot_id: Snapshot id returned by the latest computer_observe window call.
            direction: Scroll direction (up, down, left, or right).
            amount: Scroll line count (1 to 20).
            element_index: Optional element index [N] to scroll.
            x: Optional horizontal pixel coordinate to scroll at.
            y: Optional vertical pixel coordinate to scroll at.
        """

        def _build(snap: StoredObservation) -> ActionRequest:
            has_element = element_index is not None
            has_any_xy = x is not None or y is not None
            has_both_xy = x is not None and y is not None
            if has_any_xy and not has_both_xy:
                raise ComputerError(ComputerErrorCode.INVALID_TARGET)
            if has_element and has_any_xy:
                raise ComputerError(ComputerErrorCode.INVALID_TARGET)
            if has_element and snap.backend_ref is None:
                raise ComputerError(ComputerErrorCode.ELEMENTS_UNAVAILABLE)
            if has_both_xy and snap.frame is None:
                raise ComputerError(ComputerErrorCode.SCREENSHOT_REQUIRED)
            assert snap.window_id is not None
            return ActionRequest(
                kind="scroll",
                window_id=snap.window_id,
                backend_ref=snap.backend_ref,
                element_index=element_index,
                x=x,
                y=y,
                direction=direction,
                amount=amount,
            )

        return await _run_action(runtime, snapshot_id, _build)

    @tool("computer_drag", parse_docstring=True)
    async def computer_drag_tool(
        runtime: Runtime,
        snapshot_id: str,
        from_x: Annotated[float, Field(ge=0, allow_inf_nan=False)],
        from_y: Annotated[float, Field(ge=0, allow_inf_nan=False)],
        to_x: Annotated[float, Field(ge=0, allow_inf_nan=False)],
        to_y: Annotated[float, Field(ge=0, allow_inf_nan=False)],
    ) -> str:
        """Drag between two screenshot pixel coordinates inside the observed window. Call computer tools one at a time.

        Args:
            snapshot_id: Snapshot id returned by the latest computer_observe window call.
            from_x: Starting horizontal pixel coordinate.
            from_y: Starting vertical pixel coordinate.
            to_x: Ending horizontal pixel coordinate.
            to_y: Ending vertical pixel coordinate.
        """

        def _build(snap: StoredObservation) -> ActionRequest:
            if snap.frame is None:
                raise ComputerError(ComputerErrorCode.SCREENSHOT_REQUIRED)
            assert snap.window_id is not None
            return ActionRequest(
                kind="drag",
                window_id=snap.window_id,
                backend_ref=snap.backend_ref,
                x=from_x,
                y=from_y,
                to_x=to_x,
                to_y=to_y,
            )

        return await _run_action(runtime, snapshot_id, _build)

    @tool("computer_request_takeover", parse_docstring=True)
    async def computer_request_takeover_tool(
        runtime: Runtime,
        reason: Annotated[str, Field(min_length=1, max_length=500)],
    ) -> str:
        """Ask the human user to take control of the desktop for login, secrets, CAPTCHAs, or sensitive steps. Call computer tools one at a time.

        Args:
            reason: Short explanation of why human takeover is needed.
        """
        _ = (runtime, reason)
        return _internal_error_json()

    computer_request_takeover_tool.metadata = {
        **(computer_request_takeover_tool.metadata or {}),
        COMPUTER_TAKEOVER_BUILTIN_METADATA_KEY: True,
    }

    @tool("computer_session_close", parse_docstring=True)
    async def computer_session_close_tool(runtime: Runtime) -> str:
        """Close the active desktop session and release its consent lease. Call computer tools one at a time."""
        try:
            _check_not_subagent(runtime)
            try:
                key = session_key_from_context(runtime)
            except ComputerError:
                return json.dumps({"closed": False})
            closed = await get_computer_session_manager().close(key)
            return json.dumps({"closed": closed})
        except ComputerError as err:
            return _error_json(err)
        except Exception:
            logger.exception("computer_session_close failed unexpectedly")
            return _internal_error_json()

    tools: list[BaseTool] = [
        computer_setup_status_tool,
        computer_session_start_tool,
        computer_observe_tool,
        computer_click_tool,
        computer_type_tool,
    ]

    if cfg.secrets:

        @tool("computer_type_secret", parse_docstring=True)
        async def computer_type_secret_tool(
            runtime: Runtime,
            snapshot_id: str,
            secret_ref: Annotated[str, Field(min_length=1, max_length=64)],
            element_index: Annotated[int | None, Field(ge=0)] = None,
        ) -> str:
            """Type an operator-configured secret by reference name. Every call needs human approval.
            The secret value stays out of the tool arguments and result. Later observations, including screenshots, may reveal it.
            Use a password field. Call computer tools one at a time.

            Args:
                snapshot_id: Snapshot id returned by the latest computer_observe window call.
                secret_ref: Name of a configured secret reference; never the secret itself.
                element_index: Optional element index [N] of the field to type into, preferably a password field.
            """
            try:
                _check_interactive(runtime)
                if secret_ref not in cfg.secrets:
                    raise _unknown_secret_ref_error(secret_ref)
            except ComputerError as err:
                return _error_json(err)

            def _build(snap: StoredObservation) -> ActionRequest:
                if element_index is not None and snap.backend_ref is None:
                    raise ComputerError(ComputerErrorCode.ELEMENTS_UNAVAILABLE)
                assert snap.window_id is not None
                # Read the environment only after lease, controller, and snapshot checks passed.
                return ActionRequest(
                    kind="type",
                    window_id=snap.window_id,
                    backend_ref=snap.backend_ref,
                    element_index=element_index,
                    text=_resolve_secret_value(cfg, secret_ref),
                )

            return await _run_action(runtime, snapshot_id, _build, sensitive=True)

        computer_type_secret_tool.description = f"{computer_type_secret_tool.description} Configured secret references: {', '.join(sorted(cfg.secrets))}."
        tools.append(computer_type_secret_tool)

    tools += [
        computer_key_tool,
        computer_scroll_tool,
        computer_drag_tool,
        computer_request_takeover_tool,
        computer_session_close_tool,
    ]

    if cfg.backend == "local_cua_driver" and cfg.local_driver.allow_agent_install and local_driver_refusal(config) is None:

        @tool("computer_install", parse_docstring=True)
        async def computer_install_tool(
            runtime: Runtime,
            backend: Literal["local_cua_driver"] = "local_cua_driver",
        ) -> str:
            """Install the pinned MIT cua-driver runtime for single-user local mode. Call computer tools one at a time.

            Args:
                backend: Backend runtime to install (local_cua_driver).
            """
            _ = backend
            try:
                context = _check_not_subagent(runtime)
                if not resolve_run_interaction_policy({"context": context}).allows_clarification:
                    raise ComputerError(ComputerErrorCode.NON_INTERACTIVE)
                if cfg.backend != "local_cua_driver" or not cfg.local_driver.allow_agent_install or local_driver_refusal(config) is not None:
                    raise ComputerError(ComputerErrorCode.INSTALL_REFUSED)
                try:
                    installed = await asyncio.to_thread(install_cua_driver)
                except CuaInstallError as err:
                    logger.warning("cua-driver installation failed with code %s", err.code)
                    raise ComputerError(ComputerErrorCode.INSTALL_FAILED) from None
                status = await asyncio.to_thread(get_setup_status, config)
                return json.dumps(
                    {
                        "installed": True,
                        "version": installed.version,
                        "permissions": dict(status.permissions),
                        "next": "Grant Accessibility and Screen Recording to the DeerFlow host process if they are false, then call computer_session_start.",
                    }
                )
            except ComputerError as err:
                return _error_json(err)
            except Exception:
                logger.exception("computer_install failed unexpectedly")
                return _internal_error_json()

        tools.append(computer_install_tool)

    return tools
