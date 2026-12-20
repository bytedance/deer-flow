"""Plan-time policies. Verification of a frozen plan never prepares new inputs."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Protocol

from ..bundle import ExperimentRecord
from ..comparison import PlanRefused
from ..materials import PreparedArm
from ..materials.skill import SkillTree, stage_skill_catalog
from ..spec import Comparison, ExperimentSpec
from .registry import builtin

PreparedArms = dict[str, PreparedArm]


class Intervention(Protocol):
    """Prepare once at plan time. Verify a frozen design without preparing it again."""

    def validate(self) -> None: ...
    def apply(self, root: Path) -> PreparedArms: ...
    def describe(self, prepared: PreparedArms, tasks: list[str]) -> Comparison: ...
    def verify(self, record: ExperimentRecord, root: Path) -> None: ...


@dataclass(frozen=True)
class MaterialIntervention:
    spec: ExperimentSpec

    def validate(self) -> None:
        try:
            self.spec.validate_intervention_settings()
        except ValueError as error:
            raise PlanRefused(str(error)) from error

    def fixed_skill_materials(self, root: Path, arm: str) -> tuple[SkillTree, ...]:
        """Stage the experiment-level catalog shared by both arms."""
        return stage_skill_catalog(root, arm, self.spec.controls.skills)


def resolve_intervention(spec: ExperimentSpec) -> Intervention:
    # Both names come from the local registry. A plan cannot specify an import path.
    module, name = builtin(spec.intervention_kind).planner.split(":")
    return getattr(import_module(module, __package__), name)(spec)


def check_lever(spec: ExperimentSpec) -> None:
    resolve_intervention(spec).validate()
