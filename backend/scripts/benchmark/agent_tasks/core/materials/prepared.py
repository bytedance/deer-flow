"""One arm's settings and pre-start bindings, shared by preview and execution."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..spec import ArmSpec
from . import harness
from .skill import SkillTree

# Source identities keep their original on-disk representation for old archives.
MaterialBinding = harness.Identity | SkillTree


@dataclass(frozen=True)
class PreparedArm:
    root: Path
    arm: str
    settings: ArmSpec
    materials: tuple[MaterialBinding, ...] = ()

    @property
    def source(self) -> harness.Identity | None:
        return next((item for item in self.materials if isinstance(item, harness.Identity)), None)

    @property
    def trees(self) -> tuple[SkillTree, ...]:
        return tuple(item for item in self.materials if not isinstance(item, harness.Identity))

    def check_descriptor(self, descriptor: dict[str, Any]) -> None:
        expected = [item.name for item in self.trees]
        for item in self.trees:
            item.check_descriptor(descriptor, expected)

    def install(self, home: Path) -> tuple[Path, harness.Identity] | None:
        """Install data before Gateway startup and return any pre-import Harness binding."""
        for item in self.trees:
            item.install(self.root, self.arm, home)
        if identity := self.source:
            return harness.source_root(self.root, self.arm), identity
        return None


@dataclass(frozen=True)
class FrozenMaterials:
    """One view over the original archive fields. No paths or extra state are serialized."""

    subjects: dict[str, harness.Identity]
    previews: dict[str, dict[str, harness.Receipt]]
    materials: dict[str, tuple[SkillTree, ...]]

    @classmethod
    def capture(cls, prepared: dict[str, PreparedArm], assemblies: dict[str, dict[str, dict[str, Any]]]) -> FrozenMaterials:
        subjects = {arm: item.source for arm, item in prepared.items() if item.source is not None}
        previews = {arm: {task: harness.Receipt.model_validate(data["subject"]) for task, data in assemblies[arm].items()} for arm in subjects}
        return cls(subjects, previews, {arm: item.trees for arm, item in prepared.items() if item.trees})

    def __bool__(self) -> bool:
        return bool(self.subjects or self.materials or self.previews)

    def restore(self, root: Path, arms: dict[str, ArmSpec]) -> dict[str, PreparedArm]:
        prepared = {}
        for arm, settings in arms.items():
            source = (self.subjects[arm],) if arm in self.subjects else ()
            prepared[arm] = PreparedArm(root, arm, settings, (*source, *self.materials.get(arm, ())))
        return prepared

    def trial_problem(self, root: Path, arm: str, task: str, directory: Path, events: Callable[[], list[dict[str, Any]]]) -> tuple[str, str] | None:
        """Verify receipts offline, without importing a subject or reading the original Git repo."""
        if self.subjects:
            try:
                receipt = harness.Receipt.model_validate_json((directory / harness.SUBJECT_FILE).read_bytes())
                harness.validate_receipt(receipt, arm, self.subjects[arm], self.previews[arm][task])
            except (ValueError, OSError, KeyError):
                return "missing or incorrect source receipt", "subject_mismatch"
        try:
            catalog = self.materials.get(arm, ())
            if not catalog:
                return None
            trial_events = events()
            for item in catalog:
                item.verify_trial(root, arm, trial_events, catalog)
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            return "incorrect material or activation evidence", "material_mismatch"
        return None
