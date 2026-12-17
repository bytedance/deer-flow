"""Validate archived skill_content designs without staging inputs."""

from typing import Any

from ...materials import FrozenMaterials, SkillTree
from ...spec import Comparison, ComparisonPolicy, ExperimentSpec, SkillContentSpec
from .. import Rules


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


def validate_design(spec: dict[str, Any], rule: Comparison, frozen: FrozenMaterials, tasks: list[str]) -> None:
    definition = ExperimentSpec.model_validate(spec)
    change = definition.intervention
    if not isinstance(change, SkillContentSpec) or frozen.subjects or frozen.previews or any(len(items) != 1 for items in frozen.materials.values()):
        raise ValueError("invalid skill design")
    difference = check_skill_pair(change, {arm: items[0] for arm, items in frozen.materials.items()})
    if rule.differences != [difference]:
        raise ValueError("unexpected skill differences")


V1 = Rules(ComparisonPolicy(policy_version=1, distinct_assembly=True, descriptor_paths=("effective_policies.skill_catalog_hash",)), validate_design)
