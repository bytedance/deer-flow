"""Validate archived source_patch designs without staging inputs."""

from typing import Any

from ...materials import FrozenMaterials
from ...materials.harness import validate_receipt
from ...spec import Comparison, ComparisonPolicy, ExperimentSpec, SourcePatchSpec
from .. import Rules


def validate_design(spec: dict[str, Any], rule: Comparison, frozen: FrozenMaterials, tasks: list[str]) -> None:
    definition = ExperimentSpec.model_validate(spec)
    if (frozen.materials and not definition.controls.skills) or set(frozen.subjects) != {"control", "treatment"}:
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
    if definition.controls.skills:
        expected = [(item.name, item.revision) for item in definition.controls.skills]
        for arm in ("control", "treatment"):
            actual = [(item.name, item.revision) for item in frozen.materials.get(arm, ())]
            if actual != expected:
                raise ValueError("fixed Skill catalog disagrees with controls.skills")


V1 = Rules(ComparisonPolicy(policy_version=1, distinct_assembly=False, descriptor_paths=None), validate_design)
