"""Error codes and fixed user-facing error messages for Computer Use."""

from __future__ import annotations

from enum import StrEnum


class ComputerErrorCode(StrEnum):
    DISABLED = "DISABLED"
    SUBAGENT_FORBIDDEN = "SUBAGENT_FORBIDDEN"
    NON_INTERACTIVE = "NON_INTERACTIVE"
    BLOCKED = "BLOCKED"
    THREAD_CONTEXT_MISSING = "THREAD_CONTEXT_MISSING"
    BACKEND_NOT_CONFIGURED = "BACKEND_NOT_CONFIGURED"
    BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"
    BACKEND_INCOMPATIBLE = "BACKEND_INCOMPATIBLE"
    BACKEND_ERROR = "BACKEND_ERROR"
    CAPACITY_EXHAUSTED = "CAPACITY_EXHAUSTED"
    NO_SESSION = "NO_SESSION"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    SCOPE_DENIED = "SCOPE_DENIED"
    CONTROLLER_BUSY = "CONTROLLER_BUSY"
    STALE_SNAPSHOT = "STALE_SNAPSHOT"
    ELEMENTS_UNAVAILABLE = "ELEMENTS_UNAVAILABLE"
    INVALID_TARGET = "INVALID_TARGET"
    SCREENSHOT_REQUIRED = "SCREENSHOT_REQUIRED"
    WINDOW_NOT_FOUND = "WINDOW_NOT_FOUND"
    ACTION_REFUSED = "ACTION_REFUSED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    LOCAL_BACKEND_REFUSED = "LOCAL_BACKEND_REFUSED"
    DESKTOP_BUSY = "DESKTOP_BUSY"
    DRIVER_NOT_INSTALLED = "DRIVER_NOT_INSTALLED"
    INSTALL_REFUSED = "INSTALL_REFUSED"
    INSTALL_FAILED = "INSTALL_FAILED"
    SECRET_REF_UNKNOWN = "SECRET_REF_UNKNOWN"
    SECRET_UNAVAILABLE = "SECRET_UNAVAILABLE"
    INTERNAL = "INTERNAL"


COMPUTER_ERROR_MESSAGES: dict[ComputerErrorCode, str] = {
    ComputerErrorCode.DISABLED: "Computer Use is not enabled.",
    ComputerErrorCode.SUBAGENT_FORBIDDEN: "Computer Use tools are not available to subagents.",
    ComputerErrorCode.NON_INTERACTIVE: "This run cannot collect human consent for desktop control.",
    ComputerErrorCode.BLOCKED: "BLOCKED: this run cannot hand control to a human. Continue without takeover or report the blocker.",
    ComputerErrorCode.THREAD_CONTEXT_MISSING: "This thread has no server-issued identity; start a new conversation.",
    ComputerErrorCode.BACKEND_NOT_CONFIGURED: "The requested desktop backend is not configured.",
    ComputerErrorCode.BACKEND_UNAVAILABLE: "The desktop backend is unreachable.",
    ComputerErrorCode.BACKEND_INCOMPATIBLE: "The desktop backend does not expose the required driver operations.",
    ComputerErrorCode.BACKEND_ERROR: "The desktop backend rejected the operation.",
    ComputerErrorCode.CAPACITY_EXHAUSTED: "The desktop is in use by another conversation.",
    ComputerErrorCode.NO_SESSION: "No desktop session is active. Call computer_session_start first.",
    ComputerErrorCode.LEASE_EXPIRED: "The desktop consent lease expired. Call computer_session_start again.",
    ComputerErrorCode.SCOPE_DENIED: "This lease is observe-only.",
    ComputerErrorCode.CONTROLLER_BUSY: "The desktop is controlled by someone else right now. Issue one computer action at a time.",
    ComputerErrorCode.STALE_SNAPSHOT: "The snapshot is stale. Call computer_observe and use the new snapshot_id.",
    ComputerErrorCode.ELEMENTS_UNAVAILABLE: "This snapshot has no addressable elements. Target by pixel from a screenshot, or observe again.",
    ComputerErrorCode.INVALID_TARGET: "Provide exactly one target: element_index, or both x and y.",
    ComputerErrorCode.SCREENSHOT_REQUIRED: "Pixel coordinates need a snapshot taken with include_screenshot=true.",
    ComputerErrorCode.WINDOW_NOT_FOUND: "The window does not exist. Call computer_observe without window_id to list windows.",
    ComputerErrorCode.ACTION_REFUSED: "The desktop did not perform the action. Observe again, or target by pixel from a screenshot.",
    ComputerErrorCode.PERMISSION_DENIED: "The desktop runtime denied this operation.",
    ComputerErrorCode.LOCAL_BACKEND_REFUSED: "The local driver backend is not allowed in this deployment.",
    ComputerErrorCode.DESKTOP_BUSY: "Another DeerFlow process is controlling this host desktop.",
    ComputerErrorCode.DRIVER_NOT_INSTALLED: "The cua-driver runtime is not installed.",
    ComputerErrorCode.INSTALL_REFUSED: "Host installation is not allowed in this deployment. Ask an administrator to configure the remote desktop backend.",
    ComputerErrorCode.INSTALL_FAILED: "Installing the cua-driver runtime failed.",
    ComputerErrorCode.SECRET_REF_UNKNOWN: "The secret reference is not configured.",
    ComputerErrorCode.SECRET_UNAVAILABLE: "The secret reference has no value in the Gateway environment.",
    ComputerErrorCode.INTERNAL: "Computer Use failed unexpectedly.",
}


class ComputerError(Exception):
    """Structured, redacted error raised by Computer Use components."""

    def __init__(
        self,
        code: ComputerErrorCode,
        message: str | None = None,
        *,
        controller: str | None = None,
    ) -> None:
        self.code = code
        self.message = message if message is not None else COMPUTER_ERROR_MESSAGES[code]
        self.controller = controller
        super().__init__(self.message)
