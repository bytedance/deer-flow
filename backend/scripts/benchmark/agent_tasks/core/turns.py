"""Frozen material schedule and independently verifiable turn receipts."""

from __future__ import annotations

import hashlib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .spec import MaterialName, SnapshotName, TaskSpec

TURN_FILE = "turns.json"
SNAPSHOTS = "snapshots"


class TurnPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    uploads: dict[MaterialName, str]
    snapshots: list[SnapshotName]


class TurnReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    number: int = Field(ge=1)
    run_id: str = Field(min_length=1)
    uploads: dict[MaterialName, str]
    visible: dict[str, str]
    snapshots: dict[SnapshotName, str]
    missing: list[SnapshotName]


def schedule(task: TaskSpec) -> list[TurnPlan]:
    if all(isinstance(turn, str) for turn in task.turns):
        return []
    hashed = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in task.material_uploads()}
    return [TurnPlan(uploads={}, snapshots=[]) if isinstance(turn, str) else TurnPlan(uploads={name: hashed[name] for name in turn.uploads}, snapshots=turn.snapshots) for turn in task.turns]


def inventory(root: Path) -> dict[str, str]:
    """Hash the files in one isolated tree. Never descend into links."""
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ValueError(f"invalid directory or link: {root.name}")
    result = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"invalid file or link: {name}")
        if path.is_file():
            if path.stat().st_nlink != 1:
                raise ValueError(f"linked file: {name}")
            result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def verify_turns(directory: Path, plan: list[TurnPlan], run_ids: list[str], *, completed: bool) -> None:
    """A failed run may have only a prefix of receipts, never a later turn."""
    manifest = directory / TURN_FILE
    snapshots = directory / SNAPSHOTS
    if not plan:
        if manifest.exists() or snapshots.exists() or snapshots.is_symlink():
            raise ValueError("unexpected turn evidence")
        return
    if manifest.is_symlink():
        raise ValueError("turn manifest is a symbolic link")
    rows = TypeAdapter(list[TurnReceipt]).validate_json(manifest.read_bytes()) if manifest.exists() else []
    if len(rows) > len(plan) or [row.run_id for row in rows] != run_ids[: len(rows)] or (completed and (not rows or len(rows) != len(run_ids))):
        raise ValueError("turn receipts do not match the recorded runs")
    expected = {}
    for index, row in enumerate(rows):
        step = plan[index]
        if row.number != index + 1 or row.uploads != step.uploads or any(row.visible.get(name) != digest for name, digest in step.uploads.items()):
            raise ValueError(f"turn {index + 1} upload evidence differs from plan")
        names = {name.casefold() for name in row.visible}
        if any(name.casefold() in names for later in plan[index + 1 :] for name in later.uploads):
            raise ValueError(f"turn {index + 1} exposes future material")
        if set(row.snapshots) - set(step.snapshots) or row.missing != [name for name in step.snapshots if name not in row.snapshots]:
            raise ValueError(f"turn {index + 1} snapshot list differs from plan")
        expected.update({f"{index + 1}/{name}": digest for name, digest in row.snapshots.items()})
    actual = inventory(snapshots)
    if expected != actual:
        changed = sorted(name for name in expected.keys() | actual.keys() if expected.get(name) != actual.get(name))
        raise ValueError(f"missing, changed or extra snapshot: {changed[:3]}")
