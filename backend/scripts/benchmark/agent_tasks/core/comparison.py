"""The versioned paired design and its cross-arm validity rules. No runtime imports."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .materials import FrozenMaterials, SkillTree
from .materials.harness import validate_receipt
from .spec import Comparison, ExperimentSpec, InterventionKind, SkillContentSpec, SourcePatchSpec


class PlanRefused(ValueError):
    """The experiment cannot run as written. The message says why."""


def format_path(path: tuple[str, ...], prefix: str = "") -> str:
    """``a.b`` for a nested path; a key that holds a dot is shown as ``["a.b"]``."""
    shown = prefix
    for key in path:
        shown += f'["{key}"]' if "." in key else (f".{key}" if shown else key)
    return shown


def check_skill_pair(change: SkillContentSpec, trees: dict[str, SkillTree]) -> str:
    """Check the manifest without reading the source repository during offline grading."""
    if set(trees) != {"control", "treatment"}:
        raise ValueError("missing skill materials")
    for arm, tree in trees.items():
        if tree.name != change.skill or tree.revision != getattr(change, arm).revision or change.target not in tree.files:
            raise ValueError("skill binding disagrees with definition")
    left, right = trees["control"], trees["treatment"]
    changed = {key for key in left.files.keys() | right.files.keys() if left.files.get(key) != right.files.get(key)}
    if changed != {change.target} or left.content_sha256 == right.content_sha256:
        raise ValueError("only the SKILL.md body may differ")
    return (left.relative / change.target).as_posix()


def _validate_source(definition: ExperimentSpec, rule: Comparison, frozen: FrozenMaterials, tasks: list[str]) -> None:
    if frozen.materials or set(frozen.subjects) != {"control", "treatment"}:
        raise ValueError("missing source subjects")
    left, right = frozen.subjects["control"], frozen.subjects["treatment"]
    if (left.revision, left.baseline, left.host, left.dependencies) != (right.revision, right.baseline, right.host, right.dependencies):
        raise ValueError("different source baselines or hosts")
    if left.tree == right.tree or left.targets.keys() != right.targets.keys() or sorted(left.targets) != rule.differences or any(left.targets[k] == right.targets[k] for k in left.targets):
        raise ValueError("invalid source difference list")
    if not definition.subject or not isinstance(definition.intervention, SourcePatchSpec) or definition.subject.harness.revision != left.revision:
        raise ValueError("source baseline mismatch")
    # Validate the reference preview before comparing the treatment, in either JSON key order.
    for arm in ("control", "treatment"):
        subject = frozen.subjects[arm]
        if (getattr(definition.intervention, arm).patch is None) != (subject.patch is None) or (subject.patch is None) != (subject.tree == subject.baseline):
            raise ValueError("inconsistent source patch identity")
        for task in tasks:
            preview = frozen.previews.get(arm, {}).get(task)
            if preview is None:
                raise ValueError("missing source preview")
            validate_receipt(preview, arm, subject)
            if preview.settings_sha256 != frozen.previews["control"][task].settings_sha256:
                raise ValueError("source comparisons require the same merged settings")


def _validate_skill(definition: ExperimentSpec, rule: Comparison, frozen: FrozenMaterials, tasks: list[str]) -> None:
    change = definition.intervention
    if not isinstance(change, SkillContentSpec) or frozen.subjects or frozen.previews or any(len(items) != 1 for items in frozen.materials.values()):
        raise ValueError("invalid skill design")
    difference = check_skill_pair(change, {arm: items[0] for arm, items in frozen.materials.items()})
    if rule.differences != [difference]:
        raise ValueError("unexpected skill differences")


@dataclass(frozen=True)
class ComparisonPolicy:
    """Version 1 rules shared by preview, archive readers and pairing. No planning imports."""

    validate_materials: Callable[[ExperimentSpec, Comparison, FrozenMaterials, list[str]], None] | None = None
    distinct_assembly: bool = True
    descriptor_paths: tuple[str, ...] | None = None

    def check_diff(self, paths: list[str]) -> None:
        if self.descriptor_paths is not None and tuple(paths) != self.descriptor_paths:
            raise PlanRefused(f"expected descriptor differences {list(self.descriptor_paths)}, got {paths}")


_POLICIES: dict[InterventionKind, ComparisonPolicy] = {
    "config": ComparisonPolicy(),
    "source_patch": ComparisonPolicy(_validate_source, distinct_assembly=False),
    "skill_content": ComparisonPolicy(_validate_skill, descriptor_paths=("effective_policies.skill_catalog_hash",)),
}


def policy_for(rule: Comparison | None) -> ComparisonPolicy:
    return _POLICIES[rule.kind if rule else "config"]


def validate_design(rule: Comparison | None, spec: dict[str, Any], frozen: FrozenMaterials, tasks: list[str], paths: list[str], fingerprints: dict[str, dict[str, str]]) -> None:
    policy = policy_for(rule)
    if policy.validate_materials is None:
        if frozen or spec.get("intervention"):
            raise ValueError("material bindings without a matching comparison")
        return
    assert rule is not None
    definition = ExperimentSpec.model_validate(spec)
    if definition.intervention_kind != rule.kind:
        raise ValueError("intervention disagrees with the comparison")
    policy.validate_materials(definition, rule, frozen, tasks)
    policy.check_diff(paths)
    if policy.distinct_assembly and any(fingerprints["control"][task] == fingerprints["treatment"][task] for task in tasks):
        raise ValueError("identical planned assemblies")


def pair_reason(rule: Comparison | None, control: str | None, treatment: str | None, *, resolved: tuple[str, str] | None = None) -> str | None:
    """Old, unversioned archives use the original configuration rule."""
    if not policy_for(rule).distinct_assembly:
        # The plan validator requires distinct snapshot identities. A patch
        # may change the descriptor, but need not do so.
        return None
    if control and control == treatment:
        return "identical_assembly"
    if resolved and resolved[0] == resolved[1]:
        return "aliased_assembly"
    return None
