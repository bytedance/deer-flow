"""Describe, validate and pair a comparison without importing planning strategies."""

from __future__ import annotations

import json
import re
from typing import Any

from .materials import FrozenMaterials
from .spec import Comparison, ComparisonPolicy, ExperimentSpec, trial_order
from .spec import PlanRefused as PlanRefused


def safe_label(value: str) -> str:
    """Identifiers only. A stringified mapping or a reference is not a display name."""
    return value if re.fullmatch(r"[\w./:+-]{1,160}", value) else "(hidden)"


def setting(spec: ExperimentSpec) -> str:
    """Show only the declared setting. Child keys can be arbitrary header names."""
    if spec.intervention:
        label, control, treatment = spec.intervention.labels()
        return f"{label}   control={safe_label(control)}  treatment={safe_label(treatment)}"

    from .interventions.config.rules import changed_paths, format_path

    paths = changed_paths(spec)
    if not paths:
        return "unknown"
    section = paths[0][0]
    keys = tuple(spec.declared_lever.removeprefix("context.").split("."))
    name = safe_label(format_path(keys, "context" if section == "context" else ""))
    values = []
    for arm in ("control", "treatment"):
        value = getattr(spec.arms[arm], section)
        for key in keys:
            if not isinstance(value, dict) or key not in value:
                values.append("inherited")
                break
            value = value[key]
        else:
            values.append(json.dumps(value) if isinstance(value, bool | float | int) or value is None else "(hidden)")
    return f"{name}   control={values[0]}  treatment={values[1]}"


def describe_comparison(spec: ExperimentSpec, tasks: list[str], differences: list[str]) -> Comparison:
    from .interventions.registry import builtin

    kind = spec.intervention_kind
    return Comparison(version=2, kind=kind, differences=differences, order=trial_order(tasks, spec.trials), policy=builtin(kind).current.policy)


def policy_for(rule: Comparison | None) -> ComparisonPolicy:
    from .interventions.registry import archived_rules

    trusted = archived_rules(rule)
    return rule.policy if rule and rule.policy is not None else trusted.policy


def matches_description(frozen: Comparison | None, expected: Comparison) -> bool:
    """Verify the change and trial order under the plan's own supported rules."""
    if frozen is None:
        return False
    policy_for(frozen)
    return (frozen.kind, frozen.differences, frozen.order) == (expected.kind, expected.differences, expected.order)


def validate_design(rule: Comparison | None, spec: dict[str, Any], frozen: FrozenMaterials, tasks: list[str], paths: list[str], fingerprints: dict[str, dict[str, str]]) -> None:
    from .interventions.registry import design_rules

    rules = design_rules(rule, spec, frozen)
    if rules is None:
        return
    assert rule is not None
    rules.validate(spec, rule, frozen, tasks)
    policy = rule.policy or rules.policy
    policy.check_diff(paths)
    if policy.distinct_assembly and any(fingerprints["control"][task] == fingerprints["treatment"][task] for task in tasks):
        raise ValueError("identical planned assemblies")


def pair_reason(rule: Comparison | None, control: str | None, treatment: str | None, *, resolved: tuple[str, str] | None = None) -> str | None:
    """Old, unversioned archives use the original configuration rule."""
    if not policy_for(rule).distinct_assembly:
        return None
    if control and control == treatment:
        return "identical_assembly"
    if resolved and resolved[0] == resolved[1]:
        return "aliased_assembly"
    return None
