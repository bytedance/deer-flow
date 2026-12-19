"""Trusted local Harness materials. Nothing in this module imports the subject."""

from __future__ import annotations

import json
import re
import shutil
import sys
from importlib import metadata
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from ..repository import ROOT, run_git
from .git import digest, export_tree, tree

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


def _hash(value: object) -> str:
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


# The benchmark's top-level entries. A code root and a top-level ``*.py`` file
# are runner code: every file in them except bytecode is part of the host
# identity, whatever its suffix, because code may load it. A data root is bound
# by its own digest instead (task digests and staged copies, script hashes, the
# definition hash, material digests, the frozen environment record), so adding
# a file there that no plan uses leaves a frozen plan executable. A top-level
# file that is not Python is documentation. ``IGNORED`` is what the interpreter
# writes. A test classifies every top-level entry.
CODE_ROOTS = ("cli", "core", "runtime")
DATA_ROOTS = ("tasks", "experiments", "environments", "scripted", "docs")
IGNORED = ("__pycache__",)
HOST_PARTS = ("gateway", "extension_api", "runner")
GATEWAY = BACKEND / "app"
EXTENSION_API = BACKEND / "packages/extension-api/deerflow_extension_api"


def runner_files(root: Path | None = None) -> dict[str, str]:
    """Digest of every runner file below ``root`` (the benchmark), by relative path.

    A top-level directory that is neither declared code nor declared data is
    covered as code, so an undeclared code root can never escape the identity.
    """
    root = ROOT if root is None else root
    files: dict[str, str] = {}
    for path in sorted(root.iterdir()):
        name = path.name
        if name in IGNORED or name in DATA_ROOTS:
            continue
        if path.is_symlink():
            raise ValueError("linked runner member")
        if path.is_dir():
            files.update({f"{name}/{key}": value for key, value in tree(path).items()})
        elif path.is_file() and path.suffix == ".py":
            files[name] = digest(path.read_bytes())
        elif not path.is_file():
            raise ValueError("unexpected runner member")
    return files


def host_parts() -> dict[str, str]:
    """The fixed host by part: the Gateway, the extension API and the runner's code."""
    return {"gateway": _hash(tree(GATEWAY)), "extension_api": _hash(tree(EXTENSION_API)), "runner": _hash(runner_files())}


def host_identity() -> str:
    """One string for a source comparison's subject record; it changes when any part does."""
    return _hash(host_parts())


def dependencies() -> str:
    installed = sorted((dist.name, dist.version) for dist in metadata.distributions() if dist.name)
    locks = {name: digest((BACKEND / name).read_bytes()) for name in ("uv.lock", "pyproject.toml", "packages/harness/pyproject.toml", "packages/extension-api/pyproject.toml")}
    return _hash([sys.version, installed, locks])


def source_root(out: Path, arm: str) -> Path:
    return out / "staged" / "subjects" / arm


def read_patch(materials: Path | None, name: str) -> bytes:
    """Use the same local material and link checks at plan time and before replay."""
    if materials is None:
        raise ValueError("load the source experiment from its local YAML file")
    path = materials
    for part in name.split("/"):
        path = path / part
        if path.is_symlink():
            raise ValueError("linked source patch")
    if not path.is_file():
        raise ValueError("missing source patch")
    if not path.resolve().is_relative_to(materials.resolve()):
        raise ValueError("source patch outside experiment")
    return path.read_bytes()


def _apply(patch: bytes, root: Path, baseline: dict[str, str]) -> str:
    if not patch.strip():
        raise ValueError("empty source patch")
    # Reject metadata changes up front. Also inspect Git's parsed paths and
    # check the resulting tree, independently of the textual diff headers.
    if re.search(rb"^(?:old mode|new mode|new file mode|deleted file mode|rename |copy |GIT binary patch)", patch, re.M):
        raise ValueError("only edits of existing Python files are supported")
    rows = run_git(root, "apply", "--no-index", "--numstat", "-z", "-", data=patch).split(b"\0")
    for row in filter(None, rows):
        name = row.split(b"\t", 2)[-1].decode()
        relative = name.removeprefix(PACKAGE + "/")
        if relative == name or relative not in baseline or not re.fullmatch(r"(?:\w+/)*\w+\.py", relative):
            raise ValueError("patch outside approved Harness Python modules")
    run_git(root, "apply", "--no-index", "-p4", "--whitespace=nowarn", "-", data=patch)
    (root / "change.patch").write_bytes(patch)
    return digest(patch)


def prepare(out: Path, revision: str, patches: dict[str, bytes | None]) -> dict[str, Identity]:
    """Bind reviewed patch bytes to the matching local Harness tree for each arm."""
    left = source_root(out, "control") / "deerflow"
    base = export_tree(revision, left, PACKAGE)
    if "__init__.py" not in base:
        raise ValueError("missing Harness package")
    if base != tree(BACKEND / "packages/harness/deerflow"):
        raise ValueError("working Harness differs from pinned baseline")
    shutil.copytree(left, source_root(out, "treatment") / "deerflow")
    host, deps = host_identity(), dependencies()
    patch_hashes = {}
    trees = {}
    for arm in ARMS:
        root = source_root(out, arm)
        patch = patches[arm]
        patch_hashes[arm] = _apply(patch, root, base) if patch is not None else None
        current = tree(root / "deerflow", snapshot=True)
        if current.keys() != base.keys():
            raise ValueError("source patch changed file set")
        changed = {key for key in base if current[key] != base[key]}
        if patch is not None and not changed:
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
    return {arm: Identity(revision=revision, baseline=_hash(base), host=host, dependencies=deps, patch=patch_hashes[arm], tree=_hash(trees[arm]), targets={k: trees[arm][k] for k in diff}) for arm in ARMS}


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
