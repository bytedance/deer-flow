"""Safe, concise descriptions shared by plan and run."""

import json

from ...core.bundle import ExperimentRecord
from ...core.config import leaf_paths
from ...core.config import model_info as model_details
from ...core.spec import ExperimentSpec, TaskSpec


def setting(spec: ExperimentSpec) -> str:
    """Show simple arm overrides, never expand a model, headers or other config trees."""
    from ...core.comparison import format_path
    from ...core.interventions.config import changed_paths

    if spec.intervention:
        label, control, treatment = spec.intervention.labels()
        return f"{label}   control={control}  treatment={treatment}"

    paths = changed_paths(spec)
    if len(paths) != 1:
        return f"{spec.declared_lever} ({len(paths)} changes, see plan --json)"
    section, keys = paths[0]
    name = format_path(keys, "context" if section == "context" else "")
    values = []
    for arm in ("control", "treatment"):
        patch = leaf_paths(getattr(spec.arms[arm], section))
        if keys not in patch:
            values.append("inherited")
        elif isinstance(patch[keys], bool | float | int) or patch[keys] is None:
            values.append(json.dumps(patch[keys]))
        else:
            return f"{name} (see plan --json for values)"
    return f"{name}   control={values[0]}  treatment={values[1]}"


def preview(items: list[str]) -> str:
    names = ", ".join(items[:3])
    return names if len(items) <= 3 else f"{names} (+{len(items) - 3} more, see plan --json)"


def planned_size(count: int, repeats: int) -> str:
    size = f"{count} task{'s' if count != 1 else ''} x 2 arms x {repeats} repetition{'s' if repeats != 1 else ''}"
    return f"{count * 2 * repeats} trials ({size})"


def model_info(spec: ExperimentSpec, tasks: list[TaskSpec]) -> tuple[str, str]:
    names, mode = model_details(spec, tasks)
    return preview(names), mode


def agent_diff(record: ExperimentRecord) -> str:
    if record.comparison and record.subjects:
        assembly = preview(record.descriptor_diff) or "unchanged"
        return f"Harness files {preview(record.comparison.differences)}  |  Assembly {assembly}"
    diff = preview(record.descriptor_diff) or "No changed paths reported"
    if record.descriptor_diff == ["effective_policies.deferred_tools"]:
        diff += " (tool list unchanged)"
    return diff
