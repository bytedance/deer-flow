"""Vary a single config path or context key after the task's own settings."""

from dataclasses import dataclass
from pathlib import Path

from ...bundle import ExperimentRecord
from ...comparison import PlanRefused, describe_comparison, matches_description, pair_reason
from ...materials import PreparedArm
from ...spec import Comparison, ExperimentSpec
from ..base import PreparedArms
from .rules import arm_differences, check_config_lever


@dataclass(frozen=True)
class ConfigIntervention:
    spec: ExperimentSpec

    def validate(self) -> None:
        if self.spec.subject is not None:
            raise PlanRefused("unsupported intervention")
        check_config_lever(self.spec)

    def apply(self, root: Path) -> PreparedArms:
        # The task patch precedes these overrides, so merging waits for each task.
        return {arm: PreparedArm(root, arm, settings) for arm, settings in self.spec.arms.items()}

    def describe(self, prepared: PreparedArms, tasks: list[str]) -> Comparison:
        return describe_comparison(self.spec, tasks, arm_differences({arm: item.settings for arm, item in prepared.items()}))

    def verify(self, record: ExperimentRecord, root: Path) -> None:
        expected = self.describe(record.prepared_arms(root, self.spec), list(record.tasks))
        if record.bindings or not matches_description(record.comparison, expected):
            raise PlanRefused("configuration intervention drift")
        for task in record.tasks:
            if pair_reason(record.comparison, record.fingerprints["control"][task], record.fingerprints["treatment"][task]):
                raise PlanRefused(f"identical frozen assemblies for {task}")
