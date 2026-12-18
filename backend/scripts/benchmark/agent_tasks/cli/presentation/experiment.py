"""Safe, concise descriptions shared by plan, run and report."""

import json
import re
from typing import Any

from ...core.bundle import ExperimentRecord
from ...core.config import model_info as model_details
from ...core.interventions.config.rules import changed_paths, format_path
from ...core.spec import ExperimentSpec, TaskSpec


def safe_label(value: str) -> str:
    """Identifiers only. A stringified mapping or a reference is not a display name."""
    return value if re.fullmatch(r"[\w./:+-]{1,160}", value) else "(hidden)"


def setting(spec: ExperimentSpec) -> str:
    """Show only the declared setting. Child keys can be arbitrary header names."""
    if spec.intervention:
        label, control, treatment = spec.intervention.labels()
        return f"{label}   control={control}  treatment={treatment}"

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


def preview(items: list[str]) -> str:
    names = ", ".join(items[:3])
    return names if len(items) <= 3 else f"{names} (+{len(items) - 3} more)"


def planned_size(count: int, repeats: int) -> str:
    size = f"{count} task{'s' if count != 1 else ''} x 2 arms x {repeats} repetition{'s' if repeats != 1 else ''}"
    return f"{count * 2 * repeats} trials ({size})"


def model_info(spec: ExperimentSpec, tasks: list[TaskSpec]) -> tuple[str, str]:
    names, mode = model_details(spec, tasks)
    return preview([safe_label(name) for name in names]), mode


def run_mode(models: str, mode: str, *, previewing: bool = False) -> str:
    if mode == "scripted":
        return f"Scripted (offline)  |  {models}  |  Pipeline check only"
    label = "Mixed (scripted + LIVE)" if mode == "mixed" else "LIVE"
    flag = "requires --live, " if previewing else ""
    return f"{label}  |  {models}  |  {flag}provider charges may apply"


def environment_rows(environment: dict[str, Any] | None, *, verbose: bool = False) -> list[tuple[str, str]]:
    """Only frozen fields. Older profiles may have capabilities without version pins."""
    if not environment:
        return []
    details = [environment["profile"], f"provider {environment['provider']}"]
    if environment.get("cpus") and environment.get("memory"):
        details.extend([f"{environment['cpus']} CPU", f"{environment['memory']} memory"])
    rows = [("Environment", "  |  ".join(details))]
    capabilities = environment.get("capabilities", [])
    versions = environment.get("versions", {})
    dependencies = [f"{name}=={safe_label(version)}" for name, version in versions.items()]
    dependencies.extend(name for name in capabilities if name.startswith("python.") and name not in versions)
    if dependencies:
        rows.append(("Dependencies", ", ".join(dependencies) if verbose else preview(dependencies)))
    if verbose:
        rows.append(("Capabilities", ", ".join(capabilities)))
        for key, label in (("network", "Network"), ("image_id", "Image ID"), ("proxy_image_id", "Proxy ID")):
            if environment.get(key):
                rows.append((label, environment[key]))
    return rows


def _fingerprints(record: ExperimentRecord) -> str:
    """Compare previews across arms per task, separately from the run's identity checks."""
    control = record.fingerprints.get("control", {})
    treatment = record.fingerprints.get("treatment", {})
    total = len(record.tasks)
    known = [task for task in record.tasks if control.get(task) and treatment.get(task)]
    if not known:
        return "unknown"
    same = sum(control[task] == treatment[task] for task in known)
    parts = []
    if same < len(known):
        parts.append(f"differ on {len(known) - same}/{total}")
    if same:
        policy = record.comparison.policy if record.comparison else None
        allowed = " (allowed by the plan)" if policy and not policy.distinct_assembly else ""
        parts.append(f"same on {same}/{total}{allowed}")
    if len(known) < total:
        parts.append(f"unknown on {total - len(known)}/{total}")
    return "Across arms by task  |  " + ", ".join(parts)


def design_rows(record: ExperimentRecord, spec: ExperimentSpec) -> list[tuple[str, str]]:
    """The intervention, its effect on assembly, and the shared execution conditions."""
    comparison = record.comparison
    description = setting(spec)
    rows = [("Setting", f"{comparison.kind}  |  {description}" if comparison else description)]
    if comparison and spec.intervention:
        rows.append(("Changed", preview(comparison.differences)))
    elif comparison and len(comparison.differences) > 1:
        rows.append(("Changed", f"{len(comparison.differences)} paths under the declared setting"))
    descriptors = preview([safe_label(path) for path in record.descriptor_diff])
    rows.append(("Assembly", descriptors or "No descriptor changes recorded"))
    rows.append(("Fingerprints", _fingerprints(record)))
    if record.environment:
        rows.extend(environment_rows(record.environment.model_dump()))
    return rows
