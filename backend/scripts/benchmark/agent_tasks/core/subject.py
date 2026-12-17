"""Trusted local Harness materials. Nothing in this module imports the subject."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .spec import ROOT, ExperimentSpec

BACKEND = ROOT.parents[2]
PACKAGE = "backend/packages/harness/deerflow"
SUBJECT_FILE = "subject.json"
ARMS = ("control", "treatment")


class Identity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str
    baseline: str
    host: str
    dependencies: str
    patch: str | None
    tree: str
    targets: dict[str, str]


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    arm: Literal["control", "treatment"]
    identity: Identity
    settings_sha256: str
    loaded: dict[str, str]
    origins: dict[str, str]
    unloaded: list[str]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hash(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def tree(root: Path, *, snapshot: bool = False) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("missing or linked source root")
    files = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if not snapshot and ("__pycache__" in rel.parts or path.suffix == ".pyc"):
            continue
        if path.is_symlink():
            raise ValueError("linked source member")
        if path.is_dir():
            continue
        if not path.is_file() or path.suffix == ".pyc":
            raise ValueError("unexpected source member")
        files[rel.as_posix()] = digest(path.read_bytes())
    return files


def host_identity() -> str:
    return _hash([tree(BACKEND / "app"), tree(BACKEND / "packages/extension-api/deerflow_extension_api"), tree(ROOT)])


def dependencies() -> str:
    installed = sorted((dist.name, dist.version) for dist in metadata.distributions() if dist.name)
    locks = {name: digest((BACKEND / name).read_bytes()) for name in ("uv.lock", "pyproject.toml", "packages/harness/pyproject.toml", "packages/extension-api/pyproject.toml")}
    return _hash([sys.version, installed, locks])


def source_root(out: Path, arm: str) -> Path:
    return out / "staged" / "subjects" / arm


def _git(cwd: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
    if args[0] == "apply":
        env["GIT_CEILING_DIRECTORIES"] = str(cwd.parent.resolve())
    result = subprocess.run(["git", *args], cwd=cwd, input=data, env=env, capture_output=True)
    if result.returncode:
        raise ValueError("source patch cannot apply" if args[0] == "apply" else "missing local Harness revision")
    return result.stdout


def _baseline(revision: str, root: Path) -> dict[str, str]:
    # Read blobs directly. No checkout, filters, export substitutions or links.
    repo = BACKEND.parent
    if _git(repo, "cat-file", "-t", revision).strip() != b"commit":
        raise ValueError("expected a local commit")
    paths = {}
    for row in _git(repo, "ls-tree", "-rz", revision, "--", PACKAGE + "/").split(b"\0"):
        if not row:
            continue
        attrs, name = row.split(b"\t", 1)
        mode, kind, oid = attrs.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError("non-regular Harness source")
        paths[name.decode().removeprefix(PACKAGE + "/")] = oid
    if "__init__.py" not in paths:
        raise ValueError("missing Harness package")
    blobs = _git(repo, "cat-file", "--batch", data=b"\n".join(paths.values()) + b"\n")
    offset = 0
    for name, oid in paths.items():
        end = blobs.index(b"\n", offset)
        found, kind, size = blobs[offset:end].split()
        if found != oid or kind != b"blob":
            raise ValueError("unavailable Harness object")
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        offset = end + 1 + int(size)
        path.write_bytes(blobs[end + 1 : offset])
        offset += 1
    return tree(root, snapshot=True)


def _apply(spec: ExperimentSpec, name: str, root: Path, baseline: dict[str, str]) -> str:
    path = spec._materials
    if path is None:
        raise ValueError("load the source experiment from its local YAML file")
    for part in name.split("/"):
        path = path / part
        if path.is_symlink():
            raise ValueError("linked source patch")
    if not path.is_file():
        raise ValueError("missing source patch")
    patch = path.read_bytes()
    if not patch.strip():
        raise ValueError("empty source patch")
    # Reject metadata changes up front. Also inspect Git's parsed paths and
    # check the resulting tree, independently of the textual diff headers.
    if re.search(rb"^(?:old mode|new mode|new file mode|deleted file mode|rename |copy |GIT binary patch)", patch, re.M):
        raise ValueError("only edits of existing Python files are supported")
    rows = _git(root, "apply", "--no-index", "--numstat", "-z", "-", data=patch).split(b"\0")
    for row in filter(None, rows):
        name = row.split(b"\t", 2)[-1].decode()
        relative = name.removeprefix(PACKAGE + "/")
        if relative == name or relative not in baseline or not re.fullmatch(r"(?:\w+/)*\w+\.py", relative):
            raise ValueError("patch outside approved Harness Python modules")
    _git(root, "apply", "--no-index", "-p4", "--whitespace=nowarn", "-", data=patch)
    (root / "change.patch").write_bytes(patch)
    return digest(patch)


def prepare(spec: ExperimentSpec, out: Path) -> dict[str, Identity]:
    assert spec.subject and spec.intervention
    revision = spec.subject.harness.revision
    left = source_root(out, "control") / "deerflow"
    base = _baseline(revision, left)
    if base != tree(BACKEND / "packages/harness/deerflow"):
        raise ValueError("working Harness differs from pinned baseline")
    shutil.copytree(left, source_root(out, "treatment") / "deerflow")
    host, deps = host_identity(), dependencies()
    patches = {}
    trees = {}
    for arm in ARMS:
        root = source_root(out, arm)
        name = getattr(spec.intervention, arm).patch
        patches[arm] = _apply(spec, name, root, base) if name else None
        current = tree(root / "deerflow", snapshot=True)
        if current.keys() != base.keys():
            raise ValueError("source patch changed file set")
        changed = {key for key in base if current[key] != base[key]}
        if name and not changed:
            raise ValueError("source patch made no change")
        for key in changed:
            if not key.endswith(".py"):
                raise ValueError("unexpected non-Python change")
            try:
                compile((root / "deerflow" / key).read_bytes(), key, "exec")
            except SyntaxError:
                raise ValueError("invalid patched Python module") from None
        trees[arm] = current
    diff = sorted(key for key in base if trees["control"][key] != trees["treatment"][key])
    if not diff:
        raise ValueError("identical Harness implementations")
    return {arm: Identity(revision=revision, baseline=_hash(base), host=host, dependencies=deps, patch=patches[arm], tree=_hash(trees[arm]), targets={k: trees[arm][k] for k in diff}) for arm in ARMS}


def verify_materials(root: Path, identity: Identity) -> None:
    if any(p.is_symlink() for p in (root, root.parent, root.parent.parent)):
        raise ValueError("linked source snapshot")
    expected = {"deerflow", "change.patch"} if identity.patch else {"deerflow"}
    if not root.is_dir() or {child.name for child in root.iterdir()} != expected:
        raise ValueError("unexpected source snapshot members")
    patch = root / "change.patch"
    if patch.is_symlink() or (digest(patch.read_bytes()) if patch.is_file() else None) != identity.patch:
        raise ValueError("source patch drift")
    files = tree(root / "deerflow", snapshot=True)
    if _hash(files) != identity.tree or any(files.get(k) != v for k, v in identity.targets.items()):
        raise ValueError("source snapshot drift")
    if _hash(tree(BACKEND / "packages/harness/deerflow")) != identity.baseline:
        raise ValueError("working Harness drift")
    if host_identity() != identity.host:
        raise ValueError("fixed host drift")
    if dependencies() != identity.dependencies:
        raise ValueError("dependency drift")


def validate_receipt(receipt: Receipt, arm: str, identity: Identity, preview: Receipt | None = None) -> None:
    if preview and receipt.settings_sha256 != preview.settings_sha256:
        raise ValueError("source run configuration differs from preview")
    if receipt.arm != arm or receipt.identity != identity:
        raise ValueError("wrong subject identity")
    if receipt.unloaded != sorted(set(identity.targets) - receipt.loaded.keys()):
        raise ValueError("inconsistent loaded modules")
    for name, sha in identity.targets.items():
        if name in receipt.loaded and receipt.loaded[name] != sha:
            raise ValueError("wrong loaded module digest")
    if "__init__.py" not in receipt.loaded or receipt.origins != expected_origins(arm):
        raise ValueError("wrong module origins")


def expected_origins(arm: str) -> dict[str, str]:
    return {
        "deerflow": f"staged/subjects/{arm}/deerflow",
        "app.gateway.app": "backend/app/gateway/app.py",
        "deerflow_extension_api": "backend/packages/extension-api/deerflow_extension_api",
        "scripts.benchmark.agent_tasks": "backend/scripts/benchmark/agent_tasks",
    }
