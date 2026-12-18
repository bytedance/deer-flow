"""Parent-side ownership checks, independent of the worker and its Docker handles."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from ...core.bundle import read_json
from ...core.environment import FrozenEnvironment
from ...core.spec import PlanRefused

_ROLES = {
    "sandbox": "container_id",
    "network-proxy": "proxy_id",
    "network": "network_id",
    "egress-network": "egress_id",
}
_ID = re.compile(r"[0-9a-f]{64}")

# Only trusted imports and expressions enter the program. Pins travel in argv.
# Each tuple names the module, the version expression and a smoke check.
_PYTHON_PROBES = {
    "python": ("platform", "platform.python_version()", "sys.version_info.major == 3"),
    "python.duckdb": ("duckdb", "duckdb.__version__", "duckdb.sql('select 1').fetchone() == (1,)"),
    "python.openpyxl": ("openpyxl", "openpyxl.__version__", "openpyxl.Workbook().active is not None"),
    "python.sqlite3": ("sqlite3", "sqlite3.sqlite_version", "sqlite3.connect(':memory:').execute('select 1').fetchone() == (1,)"),
}


def probe_command(profile: FrozenEnvironment) -> list[str]:
    """One isolated process per preflight, including images with only files and shell."""
    shell = """set -e
echo files
probe="${TMPDIR:-/tmp}/.dfbench-probe-$$"
echo ok > "$probe"
read -r value < "$probe"
test "$value" = ok"""
    requested = [name for name in profile.capabilities if name not in ("files", "shell")]
    if not requested:
        return ["bash", "-c", shell]

    code = ["import json, sys", "pins = json.loads(sys.argv[1])"]
    for name in requested:
        module, version, smoke = _PYTHON_PROBES[name]
        code.extend(
            [
                f"print({name!r}, flush=True)",
                f"import {module}",
                f"if {name!r} in pins and {version} != pins[{name!r}]: sys.exit(1)",
                f"if not ({smoke}): sys.exit(1)",
            ]
        )
    shell += '\necho python\nexec python -c "$1" "$2"'
    return ["bash", "-c", shell, "probe", "\n".join(code), json.dumps(profile.versions)]


def _docker(endpoint: str, *args: str) -> str:
    # Do not use a context from the caller's HOME for cleanup.
    return subprocess.run(["docker", "--host", endpoint, *args], check=True, text=True, capture_output=True, timeout=30, env={"PATH": os.environ["PATH"]}).stdout.strip()


def _resources(endpoint: str, prefix: str) -> dict[str, str]:
    """Only enumerate objects carrying our exact, random attempt label, never by name prefix."""
    found = {}
    for kind in ("container", "network"):
        args = ["ls", "--no-trunc", "--filter", f"label=deerflow.bench_prefix={prefix}", "--format", "{{.ID}}"]
        if kind == "container":
            args.append("--all")
        for resource_id in _docker(endpoint, kind, *args).splitlines():
            if not _ID.fullmatch(resource_id):
                raise ValueError("unexpected Docker resource ID")
            labels = ".Config.Labels" if kind == "container" else ".Labels"
            actual = json.loads(_docker(endpoint, kind, "inspect", resource_id, "--format", "{{json " + labels + "}}"))
            role = actual.get("deerflow.role")
            allowed = ("sandbox", "network-proxy") if kind == "container" else ("network", "egress-network")
            if actual.get("deerflow.bench_prefix") != prefix or role not in allowed or _ROLES[role] in found:
                raise ValueError("ambiguous resource ownership")
            found[_ROLES[role]] = resource_id
    return found


def cleanup(endpoint: str, daemon_id: str, prefix: str, instance: dict[str, str]) -> list[str]:
    """Recover a killed worker, including a crash between network and container creation."""
    if not re.fullmatch(r"dfbench[0-9a-f]{32}", prefix) or not daemon_id or _docker(endpoint, "info", "--format", "{{.ID}}") != daemon_id:
        raise ValueError("cannot confirm the original Docker engine or resource owner")
    remaining = _resources(endpoint, prefix)
    if any(key in instance and instance[key] != value for key, value in remaining.items()):
        raise ValueError("replacement resource found")
    for key, value in remaining.items():
        if key in ("container_id", "proxy_id"):
            _docker(endpoint, "container", "rm", "--force", value)
        else:
            _docker(endpoint, "network", "rm", value)
    if _resources(endpoint, prefix):
        raise ValueError("Docker cleanup incomplete")
    return sorted(remaining)


def _endpoint() -> str:
    """Pass only the local endpoint to workers with an isolated HOME."""
    endpoint = os.getenv("DOCKER_HOST") if not os.getenv("DOCKER_CONTEXT") else None
    if not endpoint:
        endpoint = subprocess.run(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
    if not endpoint.startswith("unix:///"):
        raise ValueError("AIO benchmarks require a local Docker Unix socket")
    return endpoint


class AioDocker:
    def __init__(self, profile: FrozenEnvironment):
        self.profile = profile
        self.instance: dict[str, str] | None = None

    def preflight(self) -> FrozenEnvironment:
        """Resolve local IDs before assembly. Never install packages during an experiment."""
        try:
            endpoint = _endpoint()
            version = _docker(endpoint, "version", "--format", "{{.Server.Version}}")
            if int(version.split(".")[0]) < 28:
                raise PlanRefused("isolated AIO needs Docker Engine 28 or newer")
            ids = {key + "_id": _docker(endpoint, "image", "inspect", "--format", "{{.Id}}", str(getattr(self.profile, key))) for key in ("image", "proxy_image")}
            frozen = FrozenEnvironment.model_validate({**self.profile.model_dump(), **ids})
            entrypoint, *args = probe_command(frozen)
            try:
                _docker(endpoint, "run", "--pull=never", "--network=none", "--rm", "--entrypoint", entrypoint, ids["image_id"], *args)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                # A probe prints each capability before trying it. Never relay Docker output.
                if isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 125:
                    raise
                output = exc.stdout or ""
                markers = (output.decode(errors="replace") if isinstance(output, bytes) else output).splitlines()
                failed = next((name for name in reversed(markers) if name in frozen.capabilities or name == "python"), "shell")
                raise PlanRefused(f"Docker preflight failed for capability {failed}") from exc
            return frozen
        except (OSError, subprocess.SubprocessError) as exc:
            raise PlanRefused(f"Docker preflight failed. Check the local engine, build {self.profile.image} and load {self.profile.proxy_image} with the pinned dependencies.") from exc

    def worker_env(self, prefix: str | None) -> dict[str, str]:
        self.profile.require_resolved()
        if not re.fullmatch(r"dfbench[0-9a-f]{32}", prefix or ""):
            raise ValueError("missing Docker attempt prefix")
        return {
            "DOCKER_HOST": _endpoint(),
            "DEER_FLOW_SANDBOX_CPUS": str(self.profile.cpus),
            "DEER_FLOW_SANDBOX_MEMORY": str(self.profile.memory),
            "AGENT_TASKS_CONTAINER_PREFIX": str(prefix),
        }

    def bind(self, journal: Path, attempt_id: str) -> tuple[dict[str, str], dict[str, str]]:
        self.journal = journal
        self.prefix = "dfbench" + attempt_id
        env = self.worker_env(self.prefix)
        self.endpoint = env["DOCKER_HOST"]
        self.daemon_id = _docker(self.endpoint, "info", "--format", "{{.ID}}")
        if not self.daemon_id or _resources(self.endpoint, self.prefix):
            raise ValueError("Docker engine unavailable or attempt already in use")
        env["AGENT_TASKS_ENV_DIR"] = str(journal)
        return env, {"daemon_id": self.daemon_id, "prefix": self.prefix}

    def inspect(self) -> dict:
        instance_file = self.journal / "instance.json"
        if self.journal.is_symlink() or not self.journal.is_dir() or instance_file.is_symlink():
            raise ValueError("untrusted instance record")
        try:
            instance = read_json(instance_file)
        except FileNotFoundError:
            # Only a crash before registration permits recovery by attempt label alone.
            self.instance = {}
            raise
        if not isinstance(instance, dict) or not all(isinstance(instance.get(k), str) and _ID.fullmatch(instance[k]) for k in _ROLES.values()):
            raise ValueError("incomplete physical resource IDs")
        self.instance = {k: instance[k] for k in _ROLES.values()}
        if any((self.journal / f).is_symlink() for f in ("intent.json", "violation")):
            raise ValueError("linked environment journal member")
        intent = read_json(self.journal / "intent.json")
        if (self.journal / "violation").exists() or not isinstance(intent, dict) or intent.get("prefix") != self.prefix:
            raise ValueError("invalid attempt")
        if instance.get("image_id") != self.profile.image_id or instance.get("proxy_image_id") != self.profile.proxy_image_id:
            raise ValueError("image mismatch")
        return {**self.instance, "image_id": self.profile.image_id, "proxy_image_id": self.profile.proxy_image_id, "network": self.profile.network, "cpus": self.profile.cpus, "memory": self.profile.memory}

    def check_cleanup(self) -> list[str]:
        if self.instance is None:
            raise ValueError("untrusted instance ID. Refusing resource removal")
        return cleanup(self.endpoint, self.daemon_id, self.prefix, self.instance)
