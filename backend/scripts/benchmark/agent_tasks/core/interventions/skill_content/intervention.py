"""Only the body of one public SKILL.md may vary across arms."""

from __future__ import annotations

from pathlib import Path

from ...bundle import ExperimentRecord
from ...comparison import PlanRefused, describe_comparison, matches_description
from ...materials import PreparedArm
from ...materials.skill import stage_skill
from ...spec import Comparison, SkillContentSpec
from ..base import MaterialIntervention, PreparedArms
from .rules import check_skill_pair


class SkillContentIntervention(MaterialIntervention):
    @property
    def change(self) -> SkillContentSpec:
        if not isinstance(self.spec.intervention, SkillContentSpec):
            raise PlanRefused("missing skill declaration")
        return self.spec.intervention

    def apply(self, root: Path) -> PreparedArms:
        change = self.change
        prepared = {}
        headers = set()
        for arm, settings in self.spec.arms.items():
            tree, header = stage_skill(root, arm, change.skill, getattr(change, arm).revision)
            headers.add(header)
            prepared[arm] = PreparedArm(root, arm, settings, (tree,))
        if len(headers) != 1:
            raise PlanRefused("skill front matter changed")
        return prepared

    def describe(self, prepared: PreparedArms, tasks: list[str]) -> Comparison:
        target = check_skill_pair(self.change, {arm: item.trees[0] for arm, item in prepared.items()})
        return describe_comparison(self.spec, tasks, [target])

    def verify(self, record: ExperimentRecord, root: Path) -> None:
        prepared = record.prepared_arms(root, self.spec)
        if not matches_description(record.comparison, self.describe(prepared, list(record.tasks))):
            raise PlanRefused("skill intervention drift")
        for arm, item in prepared.items():
            for tree in item.trees:
                tree.verify(root, arm)
