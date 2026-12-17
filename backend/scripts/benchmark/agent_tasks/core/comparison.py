"""The versioned paired design and its cross-arm validity rules. No runtime imports."""

from __future__ import annotations

import json
from typing import Any

from .config import leaf_paths
from .spec import Comparison, ExperimentSpec


class PlanRefused(ValueError):
    """The experiment cannot run as written. The message says why."""


def format_path(path: tuple[str, ...], prefix: str = "") -> str:
    """``a.b`` for a nested path; a key that holds a dot is shown as ``["a.b"]``."""
    shown = prefix
    for key in path:
        shown += f'["{key}"]' if "." in key else (f".{key}" if shown else key)
    return shown


def changed_paths(spec: ExperimentSpec) -> list[tuple[str, tuple[str, ...]]]:
    """``(section, path)`` at which the two arms' patches differ, paths as tuples of keys."""
    control, treatment = spec.arms["control"], spec.arms["treatment"]
    differing = []
    for section in ("config", "context"):
        left = leaf_paths(getattr(control, section))
        right = leaf_paths(getattr(treatment, section))
        differing += [(section, path) for path in sorted(set(left) | set(right)) if not _same(left.get(path, _MISSING), right.get(path, _MISSING))]
    return differing


def _shown(section: str, path: tuple[str, ...]) -> str:
    return format_path(("context", *path) if section == "context" else path)


def patch_difference(spec: ExperimentSpec) -> list[str]:
    """Config and context paths at which the two arms' patches differ.

    Config paths are bare (``tool_search.enabled``) and context paths carry a
    ``context.`` prefix (``context.subagent_enabled``). A key that holds a dot
    is one key and is shown as ``["a.b"]``.
    """
    return [_shown(section, path) for section, path in changed_paths(spec)]


_MISSING = object()


def _same(left: Any, right: Any) -> bool:
    """Equal in type and value: ``0`` and ``False``, or ``1`` and ``1.0``, are different settings."""
    if left is _MISSING or right is _MISSING:
        return left is right
    return json.dumps(left, sort_keys=True, default=repr) == json.dumps(right, sort_keys=True, default=repr)


def check_lever(spec: ExperimentSpec) -> None:
    """The arms must differ at the declared lever and nowhere else.

    A lever names a config path (``tool_search.enabled``) or a run context key
    (``subagent_enabled`` or ``context.subagent_enabled``); its dots separate
    keys. Patch paths are compared as tuples of keys, so a patch key that
    holds a dot never stands for a nested setting. A path counts as the lever
    only when it is the lever or lies below it: a patch that replaces a parent
    (a whole list, or a mapping set to ``None``) changes the lever's siblings
    too, so it is a stray difference. The lever must change in one place,
    config or context, not in both.
    """
    if spec.intervention:
        if not spec.subject or any(arm.config or arm.context for arm in spec.arms.values()):
            raise PlanRefused("invalid source comparison settings")
        return
    lever = spec.declared_lever
    key = lever.removeprefix("context.")
    lever_path = tuple(key.split("."))
    if not key or lever == "context" or any(not part for part in lever_path):
        raise PlanRefused(f"the declared lever {lever!r} does not name one config path or context key")
    context_only = lever.startswith("context.")

    def under_lever(section: str, path: tuple[str, ...]) -> bool:
        if section == "config" and context_only:
            return False
        return path[: len(lever_path)] == lever_path

    differing = changed_paths(spec)
    stray = [_shown(section, path) for section, path in differing if not under_lever(section, path)]
    if stray:
        raise PlanRefused(f"the arms differ outside the declared lever {lever!r}: {', '.join(stray)}")
    if not differing:
        raise PlanRefused(f"the arms' patches do not differ at the declared lever {lever!r}")
    sections = {section for section, _ in differing}
    if len(sections) > 1:
        raise PlanRefused(f"the declared lever {lever!r} differs in both config and run context: {', '.join(_shown(section, path) for section, path in differing)}; change it in one place")


def pair_reason(rule: Comparison | None, control: str | None, treatment: str | None, *, resolved: tuple[str, str] | None = None) -> str | None:
    """Old, unversioned archives use the original configuration rule."""
    if rule and rule.kind == "source_patch":
        # The plan validator requires distinct snapshot identities. A patch
        # may change the descriptor, but need not do so.
        return None
    if control and control == treatment:
        return "identical_assembly"
    if resolved and resolved[0] == resolved[1]:
        return "aliased_assembly"
    return None
