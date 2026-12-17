"""Read pinned local Git objects and hash file trees without a checkout."""

import hashlib
import os
import re
import subprocess
from pathlib import Path

from ..spec import ROOT

BACKEND = ROOT.parents[2]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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


def run_git(cwd: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
    if args[0] == "apply":
        env["GIT_CEILING_DIRECTORIES"] = str(cwd.parent.resolve())
    result = subprocess.run(["git", *args], cwd=cwd, input=data, env=env, capture_output=True)
    if result.returncode:
        raise ValueError("source patch cannot apply" if args[0] == "apply" else "missing local Git revision")
    return result.stdout


def export_tree(revision: str, root: Path, package: str) -> dict[str, str]:
    # Read blobs directly. No checkout, filters, export substitutions or links.
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or not re.fullmatch(r"(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+", package):
        raise ValueError("expected a pinned revision and package path")
    repo = BACKEND.parent
    if run_git(repo, "cat-file", "-t", revision).strip() != b"commit":
        raise ValueError("expected a local commit")
    paths = {}
    for row in run_git(repo, "ls-tree", "-rz", revision, "--", package + "/").split(b"\0"):
        if not row:
            continue
        attrs, name = row.split(b"\t", 1)
        mode, kind, oid = attrs.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError("non-regular Git material")
        relative = name.decode().removeprefix(package + "/")
        if not relative or "\\" in relative or any(part in ("", ".", "..") or ":" in part for part in relative.split("/")):
            raise ValueError("unsafe material name")
        paths[relative] = oid
    if not paths:
        raise ValueError(f"missing Git material {package}")
    blobs = run_git(repo, "cat-file", "--batch", data=b"\n".join(paths.values()) + b"\n")
    offset = 0
    for name, oid in paths.items():
        end = blobs.index(b"\n", offset)
        found, kind, size = blobs[offset:end].split()
        if found != oid or kind != b"blob":
            raise ValueError("unavailable Git object")
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        offset = end + 1 + int(size)
        with path.open("xb") as target:
            target.write(blobs[end + 1 : offset])
        offset += 1
    return tree(root, snapshot=True)
