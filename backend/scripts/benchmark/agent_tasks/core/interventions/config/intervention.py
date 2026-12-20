"""Vary a single config path or context key after the task's own settings."""

from dataclasses import dataclass
from pathlib import Path

from ...bundle import ExperimentRecord
from ...comparison import (
    PlanRefused,
    describe_comparison,
    matches_description,
    pair_reason,
)
from ...materials import PreparedArm
from ...spec import Comparison
from ..base import MaterialIntervention, PreparedArms
from .rules import arm_differences, check_config_lever


@dataclass(frozen=True)
class ConfigIntervention(MaterialIntervention):
    def validate(self) -> None:
        if self.spec.subject is not None:
            raise PlanRefused("unsupported intervention")
        check_config_lever(self.spec)

    def apply(self, root: Path) -> PreparedArms:
        # The task patch precedes these overrides, so merging waits for each task.
        return {arm: PreparedArm(root, arm, settings, self.fixed_skill_materials(root, arm)) for arm, settings in self.spec.arms.items()}

    def describe(self, prepared: PreparedArms, tasks: list[str]) -> Comparison:
        return describe_comparison(
            self.spec,
            tasks,
            arm_differences({arm: item.settings for arm, item in prepared.items()}),
        )

    def verify(self, record: ExperimentRecord, root: Path) -> None:
        prepared = record.prepared_arms(root, self.spec)
        expected = self.describe(prepared, list(record.tasks))
        if bool(record.bindings) != bool(self.spec.controls.skills) or not matches_description(record.comparison, expected):
            raise PlanRefused("configuration intervention drift")
        if self.spec.controls.skills:
            expected_catalog = [(item.name, item.revision) for item in self.spec.controls.skills]
            for arm, item in prepared.items():
                if [(tree.name, tree.revision) for tree in item.trees] != expected_catalog:
                    raise PlanRefused("fixed Skill catalog drift")
                for tree in item.trees:
                    tree.verify(root, arm)
        for task in record.tasks:
            if pair_reason(
                record.comparison,
                record.fingerprints["control"][task],
                record.fingerprints["treatment"][task],
            ):
                raise PlanRefused(f"identical frozen assemblies for {task}")
