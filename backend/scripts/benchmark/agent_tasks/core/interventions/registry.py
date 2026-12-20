"""One trusted registration per kind. Only planning loads the implementation."""

from dataclasses import dataclass
from typing import Any

from ..materials import FrozenMaterials
from ..spec import Comparison, InterventionKind, PlanRefused
from . import Rules
from .config import rules as config
from .skill_content import rules as skill_content
from .source_patch import rules as source_patch


@dataclass(frozen=True)
class Builtin:
    planner: str
    versions: tuple[Rules, ...]

    def __post_init__(self) -> None:
        versions = [rules.policy.policy_version for rules in self.versions]
        if not versions or versions != sorted(set(versions)):
            raise ValueError("register policy versions in increasing order")

    @property
    def current(self) -> Rules:
        return self.versions[-1]

    def at(self, version: int) -> Rules:
        for rules in self.versions:
            if rules.policy.policy_version == version:
                return rules
        raise ValueError(f"unsupported comparison policy version {version}")


_BUILTINS: dict[InterventionKind, Builtin] = {
    "config": Builtin(".config.intervention:ConfigIntervention", (config.V1,)),
    "source_patch": Builtin(".source_patch.intervention:SourcePatchIntervention", (source_patch.V1,)),
    "skill_content": Builtin(".skill_content.intervention:SkillContentIntervention", (skill_content.V1,)),
}


def builtin(kind: InterventionKind) -> Builtin:
    try:
        return _BUILTINS[kind]
    except KeyError as error:
        raise PlanRefused("unsupported intervention") from error


def archived_rules(rule: Comparison | None) -> Rules:
    # Pre-comparison archives are configuration experiments. Comparison v1
    # has no policy field and always means policy v1, never today's default.
    kind = rule.kind if rule is not None else "config"
    recorded = rule.policy if rule is not None else None
    trusted = builtin(kind).at(recorded.policy_version if recorded is not None else 1)
    if recorded is not None and recorded != trusted.policy:
        raise PlanRefused("comparison policy disagrees with its registered version")
    return trusted


def design_rules(rule: Comparison | None, spec: dict[str, Any], frozen: FrozenMaterials) -> Rules | None:
    # Early config plans deferred identical fingerprints to pairing and did
    # not require a complete definition. Continue to report those invalid pairs.
    controls = spec.get("controls") or {}
    if rule is None or (rule.version == 1 and rule.kind == "config" and not controls.get("skills")):
        config.check_bindings(spec, frozen)
        return None
    return archived_rules(rule)
