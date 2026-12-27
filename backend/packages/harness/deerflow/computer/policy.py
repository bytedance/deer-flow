"""Registration and deployment policy checks for Computer Use."""

from __future__ import annotations

from typing import NamedTuple

from deerflow.config.computer_use_config import ComputerUseConfig
from deerflow.config.deployment_config import (
    gateway_worker_count,
    is_auth_disabled,
    is_explicit_production_environment,
    multi_instance_declaration,
)

COMPUTER_TOOL_GROUP = "computer"
CONSENT_TOOL_SESSION_START = "computer_session_start"
CONSENT_TOOL_INSTALL = "computer_install"
CONSENT_TOOL_TYPE_SECRET = "computer_type_secret"

_MULTI_PROCESS_MESSAGE = "Computer Use sessions are process-local; run a single Gateway process."


class ComputerBlocker(NamedTuple):
    code: str
    message: str


def registration_blockers(config: object) -> tuple[ComputerBlocker, ...]:
    """Return ordered prerequisites blocking registration of Computer Use tools."""
    cfg = getattr(config, "computer_use", None)
    if not (isinstance(cfg, ComputerUseConfig) and cfg.enabled is True):
        return (ComputerBlocker("DISABLED", "computer_use.enabled is false."),)

    blockers: list[ComputerBlocker] = []
    hitl = getattr(config, "hitl_approval", None)
    if getattr(hitl, "enabled", False) is not True:
        blockers.append(
            ComputerBlocker(
                "HITL_DISABLED",
                "hitl_approval.enabled must be true before Computer Use tools are registered.",
            )
        )
    else:
        always_ask = getattr(hitl, "always_ask_tools", ()) or ()
        if CONSENT_TOOL_SESSION_START not in always_ask:
            blockers.append(
                ComputerBlocker(
                    "SESSION_START_NOT_ALWAYS_ASK",
                    "Add computer_session_start to hitl_approval.always_ask_tools.",
                )
            )
        if cfg.backend == "local_cua_driver" and cfg.local_driver.allow_agent_install and CONSENT_TOOL_INSTALL not in always_ask:
            blockers.append(
                ComputerBlocker(
                    "INSTALL_NOT_ALWAYS_ASK",
                    "Add computer_install to hitl_approval.always_ask_tools, or set computer_use.local_driver.allow_agent_install to false.",
                )
            )
        if cfg.secrets and CONSENT_TOOL_TYPE_SECRET not in always_ask:
            blockers.append(
                ComputerBlocker(
                    "TYPE_SECRET_NOT_ALWAYS_ASK",
                    "Add computer_type_secret to hitl_approval.always_ask_tools, or remove computer_use.secrets.",
                )
            )

    if gateway_worker_count() > 1 or multi_instance_declaration(config) is not None:
        blockers.append(ComputerBlocker("MULTI_PROCESS", _MULTI_PROCESS_MESSAGE))

    return tuple(blockers)


def local_driver_refusal(config: object) -> ComputerBlocker | None:
    """Return the first deployment refusal for the local host driver, or None when allowed.

    Local host control is fail-closed and requires single-user local mode outside
    production on a single Gateway process. Caller identity never relaxes this check.
    """
    if is_explicit_production_environment():
        return ComputerBlocker("LOCAL_PRODUCTION", "The local driver backend is refused in production environments.")
    if not is_auth_disabled():
        return ComputerBlocker(
            "LOCAL_MULTI_USER",
            "The local driver backend requires single-user local mode (DEER_FLOW_AUTH_DISABLED=1 outside production).",
        )
    if gateway_worker_count() > 1 or multi_instance_declaration(config) is not None:
        return ComputerBlocker("MULTI_PROCESS", _MULTI_PROCESS_MESSAGE)
    return None


def llm_type_of(model: object) -> str | None:
    """Return ``_llm_type`` from ``model`` or up to three ``.bound`` wrapper layers."""
    current: object | None = model
    for _ in range(4):
        if current is None:
            return None
        llm_type = getattr(current, "_llm_type", None)
        if isinstance(llm_type, str):
            return llm_type
        current = getattr(current, "bound", None)
    return None


def model_accepts_images(model_config: object | None, chat_model: object | None) -> bool:
    """Return True only when both model config and provider runtime accept image blocks."""
    return model_config is not None and getattr(model_config, "supports_vision", False) is True and chat_model is not None and llm_type_of(chat_model) != "codex-responses"
