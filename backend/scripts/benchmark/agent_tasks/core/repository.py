"""Local Git operations shared by the experiment reader and material staging."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT.parents[2]


def run_git(cwd: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
    if args[0] == "apply":
        env["GIT_CEILING_DIRECTORIES"] = str(cwd.parent.resolve())
    result = subprocess.run(["git", *args], cwd=cwd, input=data, env=env, capture_output=True)
    if result.returncode:
        raise ValueError("source patch cannot apply" if args[0] == "apply" else "missing local Git revision")
    return result.stdout


def checkout_revision() -> str:
    return run_git(BACKEND, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
