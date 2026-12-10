"""Background skill review example (#2437).

After a lead-agent run with many tool-call rounds, a background reviewer reads
the sealed run evidence, drafts one revision of a custom skill that the run
used, and stages it through the host ``SkillMutationService``. The owner
applies, discards or later reverts the candidate. Nothing publishes without the
owner.

Install via ``config.yaml -> plugins:`` with evidence, model invocation and
skill mutation grants (see README.md). Without them the service fails to start
and the Gateway reports a diagnostic; the foreground agent is unaffected.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from deerflow_extension_api import ExtensionInstall, ExtensionRegistry, extension

from deerflow_extension_skill_review.service import ReviewService, ReviewSettings, build_router
from deerflow_extension_skill_review.trigger import ReviewMiddlewareContributor, ReviewTaskLifecycle

__all__ = ["install", "settings_from_config"]

_KNOWN_KEYS = frozenset({"enabled", "threshold", "cooldown_runs", "model_role", "max_events", "max_transcript_chars", "max_queue", "timeout_seconds"})


def _int(config: Mapping[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = config.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"skill-review: config.{key} must be an integer between {low} and {high}, got {value!r}")
    return value


def settings_from_config(config: Mapping[str, Any]) -> ReviewSettings:
    """Validate the extension-private config. A typo fails the deployment, not silently."""
    unknown = sorted(set(config) - _KNOWN_KEYS)
    if unknown:
        raise ValueError(f"skill-review: unknown config keys {unknown}")
    model_role = config.get("model_role")
    if model_role is not None and (not isinstance(model_role, str) or not model_role):
        raise ValueError(f"skill-review: config.model_role must be a nonempty string, got {model_role!r}")
    timeout = config.get("timeout_seconds")
    if timeout is not None and (type(timeout) not in (int, float) or timeout <= 0):
        raise ValueError(f"skill-review: config.timeout_seconds must be a positive number, got {timeout!r}")
    return ReviewSettings(
        threshold=_int(config, "threshold", 10, 1, 1000),
        cooldown_runs=_int(config, "cooldown_runs", 3, 0, 100),
        model_role=model_role,
        max_events=_int(config, "max_events", 400, 1, 2000),
        max_transcript_chars=_int(config, "max_transcript_chars", 60_000, 1_000, 200_000),
        max_queue=_int(config, "max_queue", 8, 1, 100),
        timeout_seconds=float(timeout) if timeout is not None else None,
    )


@extension(api="0.2.13", name="skill-review")
def install(registry: ExtensionRegistry, config: Mapping[str, Any]) -> None:
    """Register the counting middleware, the lifecycle trigger, the service and its routes."""
    enabled = config.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError(f"skill-review: config.enabled must be a boolean, got {enabled!r}")
    if not enabled:
        return
    service = ReviewService(settings_from_config(config))
    registry.middlewares(ReviewMiddlewareContributor(service.counter))
    registry.task_lifecycle(ReviewTaskLifecycle(service))
    registry.service(service)
    registry.routers((build_router(service),))


_entry_point: ExtensionInstall = install
