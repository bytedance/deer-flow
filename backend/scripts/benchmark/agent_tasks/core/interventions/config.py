"""Vary a single config path or context key after the task's own settings."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..bundle import ExperimentRecord
from ..comparison import PlanRefused, format_path, pair_reason
from ..config import leaf_paths
from ..materials import PreparedArm
from ..spec import ArmSpec, Comparison, ExperimentSpec, trial_order
from .base import PreparedArms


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


@dataclass(frozen=True)
class ConfigIntervention:
    spec: ExperimentSpec

    def validate(self) -> None:
        check_config_lever(self.spec)

    def apply(self, root: Path) -> PreparedArms:
        # The task patch precedes these overrides, so merging waits for each task.
        return {arm: PreparedArm(root, arm, settings) for arm, settings in self.spec.arms.items()}

    def describe(self, prepared: PreparedArms, tasks: list[str]) -> Comparison:
        return Comparison(kind="config", differences=arm_differences({arm: item.settings for arm, item in prepared.items()}), order=trial_order(tasks, self.spec.trials))

    def verify(self, record: ExperimentRecord, root: Path) -> None:
        expected = self.describe(record.prepared_arms(root, self.spec), list(record.tasks))
        if record.bindings or record.comparison != expected:
            raise PlanRefused("configuration intervention drift")
        for task in record.tasks:
            if pair_reason(expected, record.fingerprints["control"][task], record.fingerprints["treatment"][task]):
                raise PlanRefused(f"identical frozen assemblies for {task}")
