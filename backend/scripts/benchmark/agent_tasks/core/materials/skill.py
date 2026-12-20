"""A pinned public skill and its runtime activation evidence."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ..spec import SkillControl, SkillName
from .git import digest, export_tree, tree

Sha256 = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class SkillTree(BaseModel):
    """Only the runner can bind a public skill into a fresh home."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["skill"] = "skill"
    name: SkillName
    revision: str = Field(pattern="^[0-9a-f]{40}$")
    files: dict[str, Sha256]
    content_sha256: Sha256

    @property
    def relative(self) -> Path:
        return Path("skills", "public", self.name)

    def snapshot(self, root: Path, arm: str) -> Path:
        return root / "staged" / "materials" / arm / self.relative

    def verify(self, root: Path, arm: str) -> Path:
        path = self.snapshot(root, arm)
        if any((root / part).is_symlink() for part in path.relative_to(root).parents):
            raise ValueError("linked material directory")
        if tree(path, snapshot=True) != self.files or _skill_text(path)[1] != self.content_sha256:
            raise ValueError("skill material drift")
        return path

    def install(self, root: Path, arm: str, home: Path) -> None:
        source = self.verify(root, arm)
        dest = home / self.relative
        if any((home / part).is_symlink() for part in self.relative.parents):
            raise ValueError("linked skill destination")
        shutil.copytree(source, dest, symlinks=True)
        if tree(dest, snapshot=True) != self.files:
            raise ValueError("incorrect installed skill")

    def check_descriptor(self, descriptor: dict[str, Any], expected_skills: list[str] | None = None) -> None:
        expected = expected_skills if expected_skills is not None else [self.name]
        if descriptor.get("enabled_skills") != expected:
            raise ValueError("Gateway did not load the planned skill catalog")

    def verify_trial(self, root: Path, arm: str, events: list[dict[str, Any]], catalog: tuple[SkillTree, ...] | None = None) -> None:
        self.verify(root, arm)
        # A skill can be available without being invoked. Only compare observed activations.
        expected = {item.name: item.content_sha256 for item in (catalog or (self,))}
        for event in events:
            if event.get("event_type") != "middleware:skill_activation":
                continue
            content = event["content"]
            changes = content["changes"]
            if content.get("action") != "activate" or changes.get("category") != "public" or changes.get("content_hash") != expected.get(changes.get("skill_name")):
                raise ValueError("wrong activated skill content")


def _skill_text(path: Path) -> tuple[str, str]:
    # Match SkillActivationMiddleware's text digest, separately from the raw blob hashes.
    text = (path / "SKILL.md").read_text(encoding="utf-8-sig")
    header, separator, body = text.removeprefix("---\n").partition("\n---\n")
    if not text.startswith("---\n") or not separator or not body.strip():
        raise ValueError("expected SKILL.md front matter and body")
    try:
        fields = yaml.safe_load(header)
    except yaml.YAMLError:
        raise ValueError("invalid skill front matter") from None
    if not isinstance(fields, dict) or fields.get("name") != path.name:
        raise ValueError("wrong skill name")
    return header, digest(text.encode())


def stage_skill(root: Path, arm: str, name: SkillName, revision: str) -> tuple[SkillTree, str]:
    """Export one complete tree. The intervention determines which edits are legal."""
    package = f"skills/public/{name}"
    path = root / "staged" / "materials" / arm / package
    files = export_tree(revision, path, package)
    if "SKILL.md" not in files:
        raise ValueError("missing SKILL.md")
    header, content = _skill_text(path)
    return SkillTree(name=name, revision=revision, files=files, content_sha256=content), header


def stage_skill_catalog(root: Path, arm: str, controls: list[SkillControl]) -> tuple[SkillTree, ...]:
    """Stage the same pinned public Skill catalog for one arm."""
    trees = [stage_skill(root, arm, item.name, item.revision)[0] for item in controls]
    return tuple(trees)
