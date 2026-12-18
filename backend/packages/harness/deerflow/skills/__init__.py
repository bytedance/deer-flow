from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .catalog import SkillCatalog as SkillCatalog
    from .describe import SkillSearchSetup as SkillSearchSetup
    from .describe import build_describe_skill_tool as build_describe_skill_tool
    from .describe import build_skill_search_setup as build_skill_search_setup
    from .installer import SkillAlreadyExistsError as SkillAlreadyExistsError
    from .installer import SkillSecurityScanError as SkillSecurityScanError
    from .storage import LocalSkillStorage as LocalSkillStorage
    from .storage import SkillStorage as SkillStorage
    from .storage import get_or_new_skill_storage as get_or_new_skill_storage
    from .types import Skill as Skill
    from .validation import ALLOWED_FRONTMATTER_PROPERTIES as ALLOWED_FRONTMATTER_PROPERTIES
    from .validation import _validate_skill_frontmatter as _validate_skill_frontmatter

_EXPORT_MODULES = {
    "Skill": ".types",
    "SkillCatalog": ".catalog",
    "SkillSearchSetup": ".describe",
    "build_describe_skill_tool": ".describe",
    "build_skill_search_setup": ".describe",
    "ALLOWED_FRONTMATTER_PROPERTIES": ".validation",
    "_validate_skill_frontmatter": ".validation",
    "SkillAlreadyExistsError": ".installer",
    "SkillSecurityScanError": ".installer",
    "SkillStorage": ".storage",
    "LocalSkillStorage": ".storage",
    "get_or_new_skill_storage": ".storage",
}
__all__ = list(_EXPORT_MODULES)


def __getattr__(name: str):
    # File classifiers are also used by short-lived, confined file workers.
    # Load storage, scanner and tool dependencies only for their public exports.
    if name not in _EXPORT_MODULES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(_EXPORT_MODULES[name], __name__), name)
    globals()[name] = value
    return value
