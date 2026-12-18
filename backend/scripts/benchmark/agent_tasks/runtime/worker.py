"""On-disk and subprocess protocol shared by the parent and child workers."""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import yaml

from ..core.materials.git import digest
from ..core.materials.harness import BACKEND, Identity, Receipt, expected_origins, validate_receipt, verify_materials

INPUT_FILE = "trial-input.json"
PROGRESS_FILE = "progress.json"
HOME_DIR = "home"

# Set to ``<phase>:raise``, ``<phase>:exit`` or ``<phase>:hang`` to make the
# trial process fail at the start of that phase. Tests use it; the process logs
# every injection before it acts.
FAULT_ENV = "AGENT_TASKS_FAULT"
# Set to ``1`` to count the wall budget from the start of the run phase instead
# of from the parent's start. Tests use it, so that a slow interpreter or
# Gateway start cannot spend a short budget before the run begins; the process
# logs that it is set.
BUDGET_FROM_RUN_ENV = "AGENT_TASKS_BUDGET_FROM_RUN"


def now_utc() -> str:
    return datetime.now(UTC).isoformat()


def module_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "scripts.benchmark.agent_tasks.trial", *args]


def inject_fault(phase: str) -> None:
    fault = os.environ.get(FAULT_ENV, "")
    target, _, action = fault.partition(":")
    if target != phase:
        return
    print(f"agent-tasks: injected fault {fault}", file=sys.stderr, flush=True)
    if action == "exit":
        os._exit(70)
    if action == "hang":
        threading.Event().wait()
    raise RuntimeError(f"injected fault {fault}")


def launch_subject(env: dict[str, str], root: Path, identity: Identity) -> None:
    """Pin the search path before Python processes editable installs."""
    verify_materials(root, identity)
    env["PYTHONPATH"] = os.pathsep.join([str(root), str(BACKEND)])
    env["PYTHONDONTWRITEBYTECODE"] = "1"


def check_launch(root: Path) -> None:
    import importlib.util

    if any(name == "deerflow" or name.startswith("deerflow.") for name in sys.modules):
        raise ValueError("Harness loaded before worker selection")
    spec = importlib.util.find_spec("deerflow")
    if not spec or not spec.origin or Path(spec.origin).resolve() != (root / "deerflow/__init__.py").resolve():
        raise ValueError("wrong Harness package selected")


def settings_digest(directory: Path) -> str:
    """Hash references before expansion. Check and normalize only runner-owned, attempt-specific values."""
    home = directory / HOME_DIR
    config = yaml.safe_load((home / "config.yaml").read_bytes())
    context = json.loads((directory / INPUT_FILE).read_bytes())["context"]
    if prefix := os.environ.get("AGENT_TASKS_CONTAINER_PREFIX"):
        if config["sandbox"].get("container_prefix") != prefix:
            raise ValueError("source run changed its pinned Docker prefix")
        config["sandbox"]["container_prefix"] = "<attempt>"
    for section, key, part in [("database", "sqlite_dir", "db"), ("skills", "path", "skills")]:
        if config[section][key] != str(home / part):
            raise ValueError("source run changed a pinned home path")
        config[section][key] = part
    return digest(json.dumps([config, context], sort_keys=True, separators=(",", ":")).encode())


def subject_receipt(root: Path, identity: Identity, directory: Path) -> Receipt:
    """Inspect actual imports, without forcing the changed modules to load."""
    arm = root.name
    origins = {}
    expected = expected_origins(arm)
    package = (root / "deerflow").resolve()
    loaded = {}
    for name, module in list(sys.modules.items()):
        if module is None:
            continue
        is_harness = name == "deerflow" or name.startswith("deerflow.")
        if not is_harness and name not in expected:
            continue
        filename = getattr(module, "__file__", None)
        if not filename:
            if name in expected or is_harness and any(not Path(p).resolve().is_relative_to(package) for p in getattr(module, "__path__", ())):
                raise ValueError("unverified package origin")
            continue
        path = Path(filename).resolve()
        if is_harness:
            if not path.is_relative_to(package):
                raise ValueError("Harness module loaded outside snapshot")
            relative = path.relative_to(package).as_posix()
            loaded[relative] = digest(path.read_bytes())
            if name == "deerflow":
                if relative != "__init__.py":
                    raise ValueError("unexpected Harness entry point")
                origins[name] = expected[name]
        else:
            actual = path.parent if path.name == "__init__.py" else path
            if actual != (BACKEND.parent / expected[name]).resolve():
                raise ValueError("fixed host loaded outside checkout")
            origins[name] = expected[name]
    # Recheck the sealed-in-plan snapshot after imports, too.
    verify_materials(root, identity)
    receipt = Receipt(version=1, arm=arm, settings_sha256=settings_digest(directory), identity=identity, origins=origins, loaded=loaded, unloaded=sorted(set(identity.targets) - loaded.keys()))
    validate_receipt(receipt, arm, identity)
    return receipt
