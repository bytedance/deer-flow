"""The only selection point for built-in planning strategies."""

from ..comparison import PlanRefused
from ..spec import ExperimentSpec
from .base import Intervention
from .config import ConfigIntervention
from .skill_content import SkillContentIntervention
from .source_patch import SourcePatchIntervention


def resolve_intervention(spec: ExperimentSpec) -> Intervention:
    """Config, Harness and skill interventions share the same planner."""
    if spec.intervention_kind == "config" and spec.subject is None:
        return ConfigIntervention(spec)
    if spec.intervention_kind == "source_patch":
        return SourcePatchIntervention(spec)
    if spec.intervention_kind == "skill_content":
        return SkillContentIntervention(spec)
    raise PlanRefused("unsupported intervention")


def check_lever(spec: ExperimentSpec) -> None:
    resolve_intervention(spec).validate()
