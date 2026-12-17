"""Only the body of one public SKILL.md may vary across arms."""

from __future__ import annotations

from pathlib import Path

from ..bundle import ExperimentRecord
from ..comparison import PlanRefused, check_skill_pair
from ..materials import PreparedArm
from ..materials.skill import stage_skill
from ..spec import Comparison, SkillContentSpec, trial_order
from .base import MaterialIntervention, PreparedArms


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
        return Comparison(kind="skill_content", differences=[target], order=trial_order(tasks, self.spec.trials))

    def verify(self, record: ExperimentRecord, root: Path) -> None:
        prepared = record.prepared_arms(root, self.spec)
        if record.comparison != self.describe(prepared, list(record.tasks)):
            raise PlanRefused("skill intervention drift")
        for arm, item in prepared.items():
            for tree in item.trees:
                tree.verify(root, arm)
