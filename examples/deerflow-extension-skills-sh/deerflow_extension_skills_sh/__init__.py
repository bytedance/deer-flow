"""Optional skills.sh snapshot retrieval through the extension source contract."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from deerflow_extension_api import ExtensionInstall, ExtensionRegistry, extension

from deerflow_extension_skills_sh.provider import SkillsShProvider

__all__ = ["SkillsShProvider", "install"]


@extension(api="0.2.14", name="skills-sh")
def install(registry: ExtensionRegistry, config: Mapping[str, Any]) -> None:
    """Register skills.sh when enabled and supported by the host."""
    enabled = config.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError(f"skills-sh: config.enabled must be a boolean, got {enabled!r}")
    if not enabled:
        return
    if not registry.skill_source(SkillsShProvider()):
        raise RuntimeError("This host does not support skill source providers")


_entry_point: ExtensionInstall = install
