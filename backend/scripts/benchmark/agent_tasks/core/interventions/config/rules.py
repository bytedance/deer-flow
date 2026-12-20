"""Single-lever paths and their representation in a frozen plan."""

import json
from collections.abc import Mapping
from typing import Any

from ...materials import FrozenMaterials
from ...spec import ArmSpec, Comparison, ComparisonPolicy, ExperimentSpec, PlanRefused
from .. import Rules


def format_path(path: tuple[str, ...], prefix: str = "") -> str:
    """``a.b`` for a nested path; a key that holds a dot is shown as ``["a.b"]``."""
    shown = prefix
    for key in path:
        shown += f'["{key}"]' if "." in key else (f".{key}" if shown else key)
    return shown


def leaf_paths(value: Any, prefix: tuple[str, ...] = ()) -> dict[tuple[str, ...], Any]:
    """The leaves of a patch, keyed by their path as a tuple of keys.

    A key is never split: ``{"a.b": 1}`` is the one-key path ``("a.b",)`` and
    ``{"a": {"b": 1}}`` is ``("a", "b")``, so the two never stand for each
    other. Lists, scalars and empty mappings below the top are leaves.
    """
    if isinstance(value, Mapping):
        if not value:
            return {prefix: value} if prefix else {}
        leaves: dict[tuple[str, ...], Any] = {}
        for key, item in value.items():
            leaves.update(leaf_paths(item, (*prefix, str(key))))
        return leaves
    return {prefix: value}


def changed_paths(spec: ExperimentSpec) -> list[tuple[str, tuple[str, ...]]]:
    """``(section, path)`` at which the two arms' patches differ, paths as tuples of keys."""
    return _arm_changes(spec.arms)


def _arm_changes(arms: dict[str, ArmSpec]) -> list[tuple[str, tuple[str, ...]]]:
    control, treatment = arms["control"], arms["treatment"]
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
    return arm_differences(spec.arms)


def arm_differences(arms: dict[str, ArmSpec]) -> list[str]:
    return [_shown(section, path) for section, path in _arm_changes(arms)]


_MISSING = object()


def _same(left: Any, right: Any) -> bool:
    """Equal in type and value: ``0`` and ``False``, or ``1`` and ``1.0``, are different settings."""
    if left is _MISSING or right is _MISSING:
        return left is right
    return json.dumps(left, sort_keys=True, default=repr) == json.dumps(right, sort_keys=True, default=repr)


def check_config_lever(spec: ExperimentSpec) -> None:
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


def check_bindings(spec: dict[str, Any], frozen: FrozenMaterials) -> None:
    controls = spec.get("controls") or {}
    if controls.get("skills"):
        if spec.get("intervention") is not None or spec.get("subject") is not None:
            return
        if set(frozen.materials) != {"control", "treatment"}:
            raise ValueError("missing fixed Skill catalog")
        return
    if frozen or spec.get("intervention") is not None or spec.get("subject") is not None:
        raise ValueError("material bindings without a matching comparison")


def validate_design(spec: dict[str, Any], rule: Comparison, frozen: FrozenMaterials, tasks: list[str]) -> None:
    check_bindings(spec, frozen)
    definition = ExperimentSpec.model_validate(spec)
    check_config_lever(definition)
    if rule.differences != patch_difference(definition):
        raise ValueError("unexpected config differences")
    if definition.controls.skills:
        expected = [(item.name, item.revision) for item in definition.controls.skills]
        for arm in ("control", "treatment"):
            actual = [(item.name, item.revision) for item in frozen.materials.get(arm, ())]
            if actual != expected:
                raise ValueError("fixed Skill catalog disagrees with controls.skills")


V1 = Rules(ComparisonPolicy(policy_version=1, distinct_assembly=True, descriptor_paths=None), validate_design)
