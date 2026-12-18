"""One Docker AIO generation per trial, using the production provider lifecycle."""

import json
import os
import re
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox
from deerflow.community.aio_sandbox.aio_sandbox_provider import AioSandboxProvider
from deerflow.community.aio_sandbox.local_backend import LocalContainerBackend, _extract_container_environment, _extract_host_port
from deerflow.community.aio_sandbox.network_proxy import RELAY_AUTH_HEADER, RELAY_TOKEN_ENV
from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo
from deerflow.config.paths import get_paths, sandbox_data_thread_id
from deerflow.skills.types import SkillCategory


def _trial_mounts(thread_id: str, user_id: str) -> dict[str, tuple[Path, bool]]:
    """Expected Docker bind sources and RW flags, independent of Docker's response."""
    paths = get_paths()
    home = Path(os.environ["DEER_FLOW_HOME"]).resolve(strict=True)
    thread = paths.thread_dir(sandbox_data_thread_id(thread_id), user_id=user_id)
    mounts = {f"/mnt/user-data/{name}": (thread / "user-data" / name, True) for name in ("workspace", "uploads", "outputs")}
    mounts["/mnt/acp-workspace"] = (thread / "acp-workspace", False)
    projection = paths.thread_skills_view_dir(thread_id, user_id=user_id)
    for category in SkillCategory:
        root = paths.skills_view_dir if category == SkillCategory.PUBLIC else paths.user_skills_view_dir(user_id)
        mounts[f"/mnt/skills/{category.value}"] = ((projection if projection.exists() else root) / category.value, False)
    if any(not path.is_relative_to(home) or path.resolve(strict=True) != path for path, _ in mounts.values()):
        raise RuntimeError("AIO mount escapes the trial home or traverses a symlink")
    return mounts


def _record_violation(operation):
    # A tool may swallow the exception. Keep the rejection visible to the parent
    # even if this trial already produced a valid instance record.
    @wraps(operation)
    def checked(self, *args, **kwargs):
        try:
            return operation(self, *args, **kwargs)
        except BaseException:
            (self.directory / "violation").write_text("AIO trial rejected\n", encoding="utf-8")
            raise

    return checked


class _TrialBackend(LocalContainerBackend):
    """Cover both initial discovery and the native backend's name-conflict retry."""

    directory: Path
    created: SandboxInfo | None = None
    instance: dict[str, str] | None = None

    def _restricted_labels(self, sandbox_id: str, role: str) -> dict[str, str]:
        return {**super()._restricted_labels(sandbox_id, role), "deerflow.bench_prefix": self._container_prefix}

    @_record_violation
    def discover(self, sandbox_id: str) -> None:
        if self._restricted_resources_status(sandbox_id) != "missing":
            raise RuntimeError("Refusing to adopt existing AIO resources")

    @_record_violation
    def create(self, thread_id: str | None, sandbox_id: str, extra_mounts=None, *, user_id: str | None = None, **kwargs) -> SandboxInfo:
        if os.environ.get("AGENT_TASKS_PREVIEW") == "1":
            raise RuntimeError("Agent assembly cannot allocate a trial sandbox")
        if self.created is not None or not thread_id or not user_id:
            raise RuntimeError("A trial requires exactly one thread-scoped AIO sandbox")
        expected = _trial_mounts(thread_id, user_id)
        if not extra_mounts or len(extra_mounts) != len(expected) or {dst: (Path(src), not ro) for src, dst, ro in extra_mounts} != expected:
            raise RuntimeError("Unexpected AIO trial mount request")
        proxy, network = self._resource_names(sandbox_id)
        intent = {
            "sandbox_id": sandbox_id,
            "prefix": self._container_prefix,
            "container_name": f"{self._container_prefix}-{sandbox_id}",
            "proxy_name": proxy,
            "network_name": network,
            "egress_name": self._egress_network_name(sandbox_id),
        }
        # Exclusive creation fences concurrent acquires and later rebuilds, even after a failed start.
        with (self.directory / "intent.json").open("x", encoding="utf-8") as stream:
            json.dump(intent, stream)
        self.mounts = expected
        self.created = super().create(thread_id, sandbox_id, extra_mounts, user_id=user_id, **kwargs)
        return self.created

    @_record_violation
    def verify(self, info: SandboxInfo) -> None:
        sid = info.sandbox_id
        name = f"{self._container_prefix}-{sid}"
        proxy_name, network = self._resource_names(sid)
        egress = self._egress_network_name(sid)
        if info is not self.created or info.container_name != name:
            raise RuntimeError("Unrecognized AIO sandbox generation")
        entries = self._inspect_container_entries([name, proxy_name])
        main, proxy = entries[name], entries[proxy_name]
        for entry, role, image in ((main, "sandbox", self._image), (proxy, "network-proxy", self._proxy_image())):
            if not entry["State"]["Running"] or entry["Image"] != image or not self._labels_match(entry["Config"]["Labels"], self._restricted_labels(sid, role)):
                raise RuntimeError(f"Unexpected AIO {role} identity")
        token = _extract_container_environment(proxy["Config"], RELAY_TOKEN_ENV)
        url = urlsplit(info.sandbox_url)
        if not token or info.request_headers.get(RELAY_AUTH_HEADER) != token or url.hostname not in ("localhost", "127.0.0.1", "::1") or not url.port or url.port != _extract_host_port(proxy, 8080):
            raise RuntimeError("AIO relay identity mismatch")
        if main["Id"] != info.container_id or not all(re.fullmatch(r"[0-9a-f]{64}", entry["Id"]) for entry in (main, proxy)):
            raise RuntimeError("AIO container ID mismatch")
        if set(main["NetworkSettings"]["Networks"]) != {network} or set(proxy["NetworkSettings"]["Networks"]) != {network, egress}:
            raise RuntimeError("Unexpected AIO network attachments")
        internal = self._inspect_network(network)
        external = self._inspect_network(egress)
        if not internal or not self._network_matches_policy(internal, sid) or not external or not self._egress_network_matches_policy(external, sid):
            raise RuntimeError("AIO network policy mismatch")
        if not self._attached_network_id(main, network) == internal.network_id == self._attached_network_id(proxy, network) or self._attached_network_id(proxy, egress) != external.network_id:
            raise RuntimeError("AIO network ID mismatch")
        actual = {mount["Destination"]: (Path(mount["Source"]).resolve(), mount["RW"]) for mount in main["Mounts"] if mount["Type"] == "bind"}
        if actual != self.mounts or len(main["Mounts"]) != len(actual):
            raise RuntimeError("AIO trial mount source or access mismatch")
        limits = main["HostConfig"]
        memory = os.environ["DEER_FLOW_SANDBOX_MEMORY"]
        if limits["NanoCpus"] != int(os.environ["DEER_FLOW_SANDBOX_CPUS"]) * 10**9 or limits["Memory"] != int(memory[:-1]) * {"g": 2**30, "m": 2**20}[memory[-1]]:
            raise RuntimeError("AIO resource limit mismatch")
        instance = {
            "container_id": main["Id"],
            "proxy_id": proxy["Id"],
            "network_id": internal.network_id,
            "egress_id": external.network_id,
            "image_id": main["Image"],
            "proxy_image_id": proxy["Image"],
        }
        if self.instance is None:
            with (self.directory / "instance.json").open("x", encoding="utf-8") as stream:
                json.dump(instance, stream)
            self.instance = instance
        elif instance != self.instance:
            raise RuntimeError("AIO resources changed during the trial")


class BenchmarkAioProvider(AioSandboxProvider):
    _backend: _TrialBackend

    def _create_backend(self) -> _TrialBackend:
        directory = Path(os.environ.get("AGENT_TASKS_ENV_DIR") or "")
        config = self._config
        if config["container_prefix"] != os.environ.get("AGENT_TASKS_CONTAINER_PREFIX"):
            raise RuntimeError("Docker prefix does not belong to the current attempt")
        if not directory.is_absolute() or not directory.is_dir() or config["network"]["mode"] != "isolated" or config["mounts"] or config.get("provisioner_url"):
            raise RuntimeError("Benchmark AIO requires a trial directory and isolated local Docker")
        if not all(re.fullmatch(r"sha256:[0-9a-f]{64}", image) for image in (config["image"], config["network"].get("proxy_image") or "")):
            raise RuntimeError("Benchmark AIO requires pinned image IDs")
        backend = _TrialBackend(
            image=config["image"],
            base_port=config["port"],
            container_prefix=config["container_prefix"],
            config_mounts=[],
            environment=config["environment"],
            network_config=config["network"],
            required_shell_sessions=config["required_shell_sessions"],
        )
        backend.directory = directory
        return backend

    @staticmethod
    def _get_lark_cli_runtime_mounts(*, user_id: str | None = None) -> list[tuple[str, str, bool]]:
        # CLI authentication is outside the declared data analysis environment.
        return []

    def _reconcile_orphans(self) -> None:
        """The parent owns crash recovery. Never adopt another worker's containers."""

    def _new_client(self, info: SandboxInfo) -> AioSandbox:
        # Runs inside the production registration rollback boundary, before client publication.
        self._backend.verify(info)
        return super()._new_client(info)
