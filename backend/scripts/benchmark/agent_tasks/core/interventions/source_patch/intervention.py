"""Compare two Harness snapshots prepared from the same trusted baseline."""

from __future__ import annotations

from pathlib import Path

from ...bundle import ExperimentRecord
from ...comparison import PlanRefused, describe_comparison, matches_description
from ...materials import PreparedArm, harness
from ...materials.git import digest
from ...spec import Comparison, SourcePatchSpec
from ..base import MaterialIntervention, PreparedArms


class SourcePatchIntervention(MaterialIntervention):
    def _patch(self, arm: str) -> bytes | None:
        change = self.spec.intervention
        if not isinstance(change, SourcePatchSpec):
            raise PlanRefused("missing source declaration")
        name = getattr(change, arm).patch
        return harness.read_patch(self.spec._materials, name) if name is not None else None

    def apply(self, root: Path) -> PreparedArms:
        if not self.spec.subject:
            raise PlanRefused("missing Harness baseline")
        sources = harness.prepare(root, self.spec.subject.harness.revision, {arm: self._patch(arm) for arm in self.spec.arms})
        return {arm: PreparedArm(root, arm, self.spec.arms[arm], (identity, *self.fixed_skill_materials(root, arm))) for arm, identity in sources.items()}

    def describe(self, prepared: PreparedArms, tasks: list[str]) -> Comparison:
        # Compare resulting bytes, not filenames mentioned by either input patch.
        control = prepared["control"].source
        if control is None:
            raise PlanRefused("missing Harness binding")
        return describe_comparison(self.spec, tasks, sorted(control.targets))

    def verify(self, record: ExperimentRecord, root: Path) -> None:
        frozen = record.prepared_arms(root, self.spec)
        if set(record.subjects) != set(self.spec.arms) or not matches_description(record.comparison, self.describe(frozen, list(record.tasks))):
            raise PlanRefused("source intervention drift")
        for arm, identity in record.subjects.items():
            harness.verify_materials(harness.source_root(root, arm), identity)
            patch = self._patch(arm)
            if (digest(patch) if patch is not None else None) != identity.patch:
                raise PlanRefused("patch drift")
            expected_catalog = [(item.name, item.revision) for item in self.spec.controls.skills]
            prepared_trees = frozen[arm].trees
            if [(tree.name, tree.revision) for tree in prepared_trees] != expected_catalog:
                raise PlanRefused("fixed Skill catalog drift")
            for tree in prepared_trees:
                tree.verify(root, arm)
