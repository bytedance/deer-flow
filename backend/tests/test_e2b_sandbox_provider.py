"""Unit tests for ``E2BSandboxProvider`` and its companion ``E2BSandbox``."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from e2b import CommandExitException, FileNotFoundException, TimeoutException
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError
from support.remote_search import RemoteSearchContract, remote_search_env, requires_search_tools, run_search

from deerflow.community.e2b_sandbox.capacity import (
    CapacityBackendError,
    ReserveStatus,
)
from deerflow.community.e2b_sandbox.e2b_sandbox_provider import MountUploadResult
from deerflow.config.paths import Paths
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.sandbox.acquire_serialization import AcquireSerializer
from deerflow.sandbox.exceptions import SandboxCapacityExceededError
from deerflow.sandbox.lease import SandboxLeaseManager
from deerflow.sandbox.read_failure import ReadFailureText

# ──────────────────────────────────────────────────────────────────────────────
# Fakes for the e2b SDK
# ──────────────────────────────────────────────────────────────────────────────


class FakeCommandsAPI:
    """Stand-in for ``client.commands``."""

    GONE = "__GONE__"
    NOT_FOUND_MSG = "The sandbox was not found: This error is likely due to sandbox timeout."

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.calls: list[str] = []
        self._responses = list(responses or [])

    def _next(self) -> Any:
        if not self._responses:
            return SimpleNamespace(stdout="BOOTSTRAP_OK", stderr="", exit_code=0)
        head = self._responses.pop(0)
        return head

    def run(self, cmd: str, envs: dict[str, str] | None = None, **kwargs) -> SimpleNamespace:
        self.calls.append(cmd)
        self.envs = getattr(self, "envs", [])
        self.envs.append(envs)
        head = self._next()
        if head == self.GONE:
            raise RuntimeError(self.NOT_FOUND_MSG)
        if callable(head):
            return head(cmd)
        if isinstance(head, SimpleNamespace):
            return head
        return SimpleNamespace(stdout=str(head), stderr="", exit_code=0)


class _FakeFileStream:
    """Minimal stand-in for ``e2b.FileStreamReader``.

    Yields fixed-size chunks and tracks whether ``close()`` was invoked so
    tests can assert we release the connection on both success and abort.
    """

    def __init__(self, data: bytes, *, chunk_size: int = 4096) -> None:
        self._data = bytes(data)
        self._chunk_size = max(1, int(chunk_size))
        self._offset = 0
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        if self.closed or self._offset >= len(self._data):
            raise StopIteration
        end = min(self._offset + self._chunk_size, len(self._data))
        chunk = self._data[self._offset : end]
        self._offset = end
        return chunk

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> _FakeFileStream:
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


class FakeFilesAPI:
    def __init__(
        self,
        store: dict[str, bytes] | None = None,
        *,
        stream_chunk_size: int = 4096,
    ) -> None:
        self.store = dict(store or {})
        self.read_calls: list[tuple[str, str | None]] = []
        self.write_calls: list[tuple[str, bytes]] = []
        self.write_streamed: list[bool] = []
        self.streams: list[_FakeFileStream] = []
        self._stream_chunk_size = stream_chunk_size

    def read(self, path: str, *, format: str | None = None):
        self.read_calls.append((path, format))
        if path not in self.store:
            raise FileNotFoundError(path)
        data = self.store[path]
        if format == "bytes":
            # e2b returns bytearray(r.content) for format="bytes".
            return bytearray(data)
        if format == "stream":
            stream = _FakeFileStream(data, chunk_size=self._stream_chunk_size)
            self.streams.append(stream)
            return stream
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data

    def write(self, path: str, content: Any) -> None:
        is_stream = hasattr(content, "read")
        if not is_stream and not isinstance(content, (str, bytes)):
            # e2b rejects bytearray and other non-str/bytes payloads; keep the
            # fake strict so a caller must normalise the pre-image to bytes.
            raise TypeError(f"Unsupported data type for file: {type(content).__name__}")
        data = content.read() if is_stream else content
        self.write_streamed.append(is_stream)
        self.write_calls.append((path, data))
        # A real sandbox stores UTF-8 bytes; encode str payloads so reads
        # return what the actual filesystem would hold.
        self.store[path] = data.encode("utf-8") if isinstance(data, str) else bytes(data)


class FakeClient:
    """Lightweight ``e2b.Sandbox`` substitute used by the provider tests."""

    def __init__(
        self,
        sandbox_id: str = "fake-sb-1",
        *,
        commands: FakeCommandsAPI | None = None,
        files: FakeFilesAPI | None = None,
    ) -> None:
        self.sandbox_id = sandbox_id
        self.commands = commands or FakeCommandsAPI()
        self.files = files or FakeFilesAPI()
        self.timeouts_set: list[int] = []
        self.killed = False
        self.closed = False

    def set_timeout(self, seconds: int) -> None:
        self.timeouts_set.append(int(seconds))

    def kill(self) -> None:
        self.killed = True

    def close(self) -> None:
        self.closed = True


class FakeSandboxClass:
    """Stand-in for ``e2b_code_interpreter.Sandbox`` (the class itself)."""

    def __init__(self) -> None:
        self.create_calls: list[dict[str, Any]] = []
        self.connect_calls: list[tuple[str, dict[str, Any]]] = []
        self.list_calls: list[dict[str, Any]] = []
        self.create_factory = lambda **kw: FakeClient(sandbox_id=f"created-{len(self.create_calls)}")
        self.connect_factory = lambda sid, **kw: FakeClient(sandbox_id=sid)
        self.list_return: Any = []

    def create(self, **kwargs: Any) -> FakeClient:
        self.create_calls.append(kwargs)
        return self.create_factory(**kwargs)

    def connect(self, sandbox_id: str, **kwargs: Any) -> FakeClient:
        self.connect_calls.append((sandbox_id, kwargs))
        return self.connect_factory(sandbox_id, **kwargs)

    def list(self, **kwargs: Any) -> Any:
        self.list_calls.append(kwargs)
        return self.list_return


class FakeOwnershipStore:
    """Shared lease state with per-provider identities for reconciliation tests."""

    supports_cross_process = True

    def __init__(
        self,
        leases: dict[str, tuple[str, str]],
        *,
        owner_id: str,
        lock: threading.Lock | None = None,
    ) -> None:
        self._leases = leases
        self._lock = lock or threading.Lock()
        self.owner_id = owner_id

    def take(self, sandbox_id: str) -> bool:
        with self._lock:
            current = self._leases.get(sandbox_id)
            if current is not None and current[1] == "del":
                return False
            self._leases[sandbox_id] = (self.owner_id, "own")
            return True

    def claim(self, sandbox_id: str, *, for_destroy: bool = False) -> bool:
        with self._lock:
            current = self._leases.get(sandbox_id)
            if current is not None and current[0] != self.owner_id:
                return False
            if current is not None and current[1] == "del" and not for_destroy:
                return False
            self._leases[sandbox_id] = (self.owner_id, "del" if for_destroy else "own")
            return True

    def renew(self, sandbox_id: str):
        from deerflow.sandbox.ownership import RenewOutcome

        with self._lock:
            current = self._leases.get(sandbox_id)
            if current is None:
                return RenewOutcome.LAPSED
            if current == (self.owner_id, "own"):
                return RenewOutcome.RENEWED
            return RenewOutcome.LOST

    def release(self, sandbox_id: str) -> None:
        with self._lock:
            if self._leases.get(sandbox_id, (None,))[0] == self.owner_id:
                self._leases.pop(sandbox_id, None)

    def owner(self, sandbox_id: str) -> str | None:
        with self._lock:
            current = self._leases.get(sandbox_id)
            return current[0] if current is not None else None

    def close(self) -> None:
        return None


def _make_provider(
    *,
    replicas: int = 3,
    idle_timeout: int = 1800,
    overflow_policy: str = "wait",
    acquire_timeout: int = 30,
    burst_limit: int = 0,
    skills_container_path: str = "/mnt/skills",
) -> Any:
    """Build a ``E2BSandboxProvider`` instance bypassing ``__init__``."""
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
    provider._lock = threading.Lock()
    provider._lifecycle_locks = {}
    provider._sandboxes = {}
    provider._thread_sandboxes = {}
    provider._acquire_serializer = AcquireSerializer(thread_name_prefix="e2b-sandbox-lock-wait")
    provider._mount_results = {}
    provider._warm_pool = OrderedDict()
    provider._eviction_tombstones = set()
    provider._evictions_in_progress = set()
    provider._eviction_attempts = {}
    provider._eviction_attempt_seq = 0
    provider._remote_ops_in_progress = set()
    provider._unowned_remote_ops_in_progress = set()
    provider._reserved_slots = 0
    provider._transitioning_slots = 0
    provider._capacity_cond = threading.Condition(provider._lock)
    provider._shutdown_called = False
    provider._shutdown_cleanup_pending = False
    provider._owner_id = "owner-a"
    provider._ownership = FakeOwnershipStore({}, owner_id=provider._owner_id)
    provider._ownership_config = SimpleNamespace(
        renewal_interval_seconds=60.0,
        ttl_multiplier=4.0,
        key_prefix="deerflow:test",
    )
    provider._deployment_capacity = None
    provider._owned_sandbox_ids = set()
    provider._acquire_inflight = set()
    provider._orphan_first_seen = {}
    provider._maintenance_stop = threading.Event()
    provider._lease_thread = None
    provider._reconcile_thread = None
    provider._config = {
        "api_key": "test-key",
        "template": "code-interpreter-v1",
        "domain": None,
        "home_dir": "/home/user",
        "skills_container_path": skills_container_path,
        "idle_timeout": idle_timeout,
        "replicas": replicas,
        "overflow_policy": overflow_policy,
        "acquire_timeout": acquire_timeout,
        "burst_limit": burst_limit,
        "mounts": [],
        "environment": {},
        "reconciliation_interval_seconds": 60.0,
        "reconciliation_grace_seconds": 30.0,
        "reconciliation_orphan_ttl_seconds": 3600.0,
        "reconciliation_max_pages": 10,
        "reconciliation_max_items": 100,
        "reconciliation_max_seconds": 10.0,
    }
    provider._start_executors()
    return provider


def _install_shared_deployment_capacity(
    *providers,
    reserve_results: list[ReserveStatus] | None = None,
) -> MagicMock:
    store = MagicMock()
    store.key = "deerflow:test:e2b-capacity"
    store.revision.return_value = 0
    store.reserve.return_value = ReserveStatus.GRANTED
    store.reconcile.return_value = True
    if reserve_results is not None:
        store.reserve.side_effect = reserve_results
    for provider in providers:
        provider._deployment_capacity = store
    return store


def _install_fake_sdk(monkeypatch, provider) -> FakeSandboxClass:
    fake_cls = FakeSandboxClass()
    monkeypatch.setattr(provider, "_get_sandbox_cls", lambda: fake_cls)
    return fake_cls


def _write_skill(root: Path, name: str) -> None:
    target = root / name / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"---\nname: {name}\ndescription: test\n---\n", encoding="utf-8")


def test_apply_mounts_uploads_only_enabled_skill_projection(monkeypatch, tmp_path):
    from deerflow.config.extensions_config import ExtensionsConfig, SkillStateConfig

    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    paths = Paths(base_dir=tmp_path)
    skills_root = tmp_path / "skills"
    _write_skill(skills_root / "public", "enabled-skill")
    _write_skill(skills_root / "public", "disabled-skill")
    (skills_root / "custom").mkdir()
    _write_skill(paths.integration_skills_dir() / "lark-cli", "enabled-integration")
    _write_skill(paths.integration_skills_dir() / "lark-cli", "disabled-integration")
    user_skills_root = paths.user_skills_dir("user-1")
    user_skills_root.mkdir(parents=True, exist_ok=True)
    (user_skills_root / "_skill_states.json").write_text(
        json.dumps({"disabled-integration": {"enabled": False}}),
        encoding="utf-8",
    )
    extensions = ExtensionsConfig(skills={"disabled-skill": SkillStateConfig(enabled=False)})
    config = SimpleNamespace(
        skills=SimpleNamespace(
            get_skills_path=lambda: skills_root,
            container_path="/mnt/skills",
            use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage",
        )
    )
    monkeypatch.setattr(mod, "get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    monkeypatch.setattr("deerflow.config.extensions_config.ExtensionsConfig.from_file", lambda *_args, **_kwargs: extensions)
    monkeypatch.setattr("deerflow.config.extensions_config.get_extensions_config", lambda: extensions)

    provider = _make_provider()
    client = FakeClient()
    provider._apply_mounts(client, user_id="user-1")

    uploaded_paths = {path for path, _content in client.files.write_calls}
    assert "/mnt/skills/public/enabled-skill/SKILL.md" in uploaded_paths
    assert "/mnt/skills/public/disabled-skill/SKILL.md" not in uploaded_paths
    assert "/mnt/skills/integrations/lark-cli/enabled-integration/SKILL.md" in uploaded_paths
    assert "/mnt/skills/integrations/lark-cli/disabled-integration/SKILL.md" not in uploaded_paths


def test_policy_scoped_thread_skips_shared_projection_during_create(
    monkeypatch,
    tmp_path,
):
    paths = Paths(base_dir=tmp_path)
    paths.thread_skills_view_dir("thread-1", user_id="user-1").mkdir(parents=True)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)

    provider = _make_provider()

    assert provider._skill_projection_mounts("user-1", "thread-1") == []


def test_sync_agent_skills_rebuilds_managed_remote_tree_despite_matching_legacy_marker(
    monkeypatch,
    tmp_path,
):
    from deerflow.skills.projection import SkillProjectionPaths

    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    root = tmp_path / "skills-view"
    projection = SkillProjectionPaths(
        public=root / "public",
        custom=root / "custom",
        legacy=root / "legacy",
        integrations=root / "integrations",
    )
    for category in (
        projection.public,
        projection.custom,
        projection.legacy,
        projection.integrations,
    ):
        category.mkdir(parents=True, exist_ok=True)
    _write_skill(projection.public, "allowed-skill")
    manifest_path = root / ".projection-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": 1,
                "source_signature": "source-a",
                "view_signature": "view-a",
            }
        ),
        encoding="utf-8",
    )
    legacy_signature = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )

    files = FakeFilesAPI(
        {
            "/mnt/skills/public/excluded-skill/SKILL.md": b"excluded",
            "/mnt/skills/.deerflow-projection-signature": legacy_signature.encode(),
            "/mnt/skills/unmanaged.txt": b"keep",
        }
    )

    def reset_remote_tree(command: str):
        assert "sudo rm -rf -- /mnt/skills;" not in command
        assert "sudo chown -R" not in command
        assert "if [ -L /mnt/skills ]" in command
        managed_paths = (
            "/mnt/skills/public",
            "/mnt/skills/custom",
            "/mnt/skills/legacy",
            "/mnt/skills/integrations",
            "/mnt/skills/.deerflow-projection-signature",
        )
        for managed_path in managed_paths:
            assert managed_path in command
        for path in list(files.store):
            if any(path == managed_path or path.startswith(f"{managed_path}/") for managed_path in managed_paths):
                files.store.pop(path)
        return SimpleNamespace(
            stdout="SKILLS_RESET_OK\n",
            stderr="",
            exit_code=0,
        )

    chmod_ok = SimpleNamespace(stdout="", stderr="", exit_code=0)
    commands = FakeCommandsAPI([reset_remote_tree, chmod_ok, reset_remote_tree, chmod_ok])
    client = FakeClient(sandbox_id="sandbox-1", commands=commands, files=files)
    provider = _make_provider()
    provider._sandboxes["sandbox-1"] = mod.E2BSandbox(
        id="sandbox-1",
        client=client,
        home_dir="/home/user",
    )

    provider.sync_agent_skills(
        "sandbox-1",
        thread_id="thread-1",
        user_id="user-1",
        projection=projection,
    )

    assert "/mnt/skills/public/excluded-skill/SKILL.md" not in files.store
    assert files.store["/mnt/skills/public/allowed-skill/SKILL.md"].startswith(b"---")
    assert files.store["/mnt/skills/unmanaged.txt"] == b"keep"
    assert "/mnt/skills/.deerflow-projection-signature" not in files.store
    assert files.read_calls == []
    first_command_count = len(commands.calls)
    first_write_count = len(files.write_calls)

    provider.sync_agent_skills(
        "sandbox-1",
        thread_id="thread-1",
        user_id="user-1",
        projection=projection,
    )

    assert len(commands.calls) == first_command_count * 2
    assert len(files.write_calls) == first_write_count * 2


def test_sync_agent_skills_serializes_reset_and_upload_for_same_thread(
    monkeypatch,
    tmp_path,
):
    from deerflow.skills.projection import SkillProjectionPaths

    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    projections: list[SkillProjectionPaths] = []
    for name in ("policy-a", "policy-b"):
        root = tmp_path / name
        projection = SkillProjectionPaths(
            public=root / "public",
            custom=root / "custom",
            legacy=root / "legacy",
            integrations=root / "integrations",
        )
        for category in (
            projection.public,
            projection.custom,
            projection.legacy,
            projection.integrations,
        ):
            category.mkdir(parents=True)
        projections.append(projection)

    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )

    first_upload_started = threading.Event()
    allow_first_upload_to_finish = threading.Event()
    second_sync_started = threading.Event()
    second_reset_started = threading.Event()
    reset_count = 0
    reset_count_lock = threading.Lock()

    def reset_remote_tree(_command: str):
        nonlocal reset_count
        with reset_count_lock:
            reset_count += 1
            current_reset = reset_count
        if current_reset == 2:
            second_reset_started.set()
        return SimpleNamespace(stdout="SKILLS_RESET_OK\n", stderr="", exit_code=0)

    commands = FakeCommandsAPI([reset_remote_tree, reset_remote_tree])
    client = FakeClient(sandbox_id="sandbox-1", commands=commands)
    provider = _make_provider()
    provider._sandboxes["sandbox-1"] = mod.E2BSandbox(
        id="sandbox-1",
        client=client,
        home_dir="/home/user",
    )

    first_projection_root = projections[0].public.parent

    def blocking_upload(_client, source, _destination, _read_only, *, budget):
        del budget
        if source.parent == first_projection_root and not first_upload_started.is_set():
            first_upload_started.set()
            assert allow_first_upload_to_finish.wait(timeout=5)

    monkeypatch.setattr(provider, "_upload_tree", blocking_upload)
    errors: list[BaseException] = []

    def sync(
        projection: SkillProjectionPaths,
        *,
        started: threading.Event | None = None,
    ) -> None:
        try:
            if started is not None:
                started.set()
            provider.sync_agent_skills(
                "sandbox-1",
                thread_id="thread-1",
                user_id="user-1",
                projection=projection,
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    first = threading.Thread(target=sync, args=(projections[0],))
    second = threading.Thread(
        target=sync,
        args=(projections[1],),
        kwargs={"started": second_sync_started},
    )
    first.start()
    assert first_upload_started.wait(timeout=5)
    second.start()
    try:
        assert second_sync_started.wait(timeout=5)
        assert not second_reset_started.wait(timeout=0.2)
    finally:
        allow_first_upload_to_finish.set()
        first.join(timeout=5)
        second.join(timeout=5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert second_reset_started.is_set()


@pytest.mark.parametrize(
    "container_path",
    [
        "skills",
        "/",
        "//mnt/skills",
        "/mnt//skills",
        "/mnt/skills/.",
        "/mnt/skills/..",
        "/mnt",
        "/mnt/user-data",
        "/mnt/acp-workspace",
        "/home",
        "/home/user",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/etc/deerflow-skills",
        "/lib",
        "/lib32",
        "/lib64",
        "/libx32",
        "/lost+found",
        "/media",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/snap",
        "/srv",
        "/sys",
        "/tmp",
        "/usr",
        "/usr/local/deerflow-skills",
        "/var",
        "/var/lib/deerflow-skills",
    ],
)
def test_sync_agent_skills_rejects_unsafe_reset_roots_before_remote_access(
    tmp_path,
    container_path,
):
    from deerflow.skills.projection import SkillProjectionPaths

    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    root = tmp_path / "skills-view"
    projection = SkillProjectionPaths(
        public=root / "public",
        custom=root / "custom",
        legacy=root / "legacy",
        integrations=root / "integrations",
    )
    client = FakeClient(sandbox_id="sandbox-1")
    provider = _make_provider()
    provider._config["skills_container_path"] = container_path
    provider._sandboxes["sandbox-1"] = mod.E2BSandbox(
        id="sandbox-1",
        client=client,
        home_dir="/home/user",
    )

    with pytest.raises(ValueError, match="safe E2B skills reset target"):
        provider.sync_agent_skills(
            "sandbox-1",
            thread_id="thread-1",
            user_id="user-1",
            projection=projection,
        )

    assert client.files.read_calls == []
    assert client.commands.calls == []


@pytest.mark.parametrize(
    ("container_path", "expected"),
    [
        ("/mnt/skills", "/mnt/skills"),
        ("/mnt/skills/", "/mnt/skills"),
        ("/home/user/skills", "/home/user/skills"),
        ("/custom-skills", "/custom-skills"),
        ("/custom/skills", "/custom/skills"),
    ],
)
def test_validate_skills_reset_root_accepts_isolated_directories(
    container_path,
    expected,
):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")

    assert mod._validate_skills_reset_root(container_path, home_dir="/home/user") == expected


@pytest.mark.parametrize(
    ("home_dir", "container_path"),
    [
        ("/opt/e2b-home", "/opt/e2b-home/skills"),
        ("/tmp/e2b-home", "/tmp/e2b-home/skills"),
    ],
)
def test_validate_skills_reset_root_accepts_isolated_custom_home_subtree(
    home_dir,
    container_path,
):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")

    assert (
        mod._validate_skills_reset_root(
            container_path,
            home_dir=home_dir,
        )
        == container_path
    )


def test_sync_agent_skills_rejects_symlinked_remote_root_before_deleting(
    monkeypatch,
    tmp_path,
):
    from deerflow.skills.projection import SkillProjectionPaths

    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    root = tmp_path / "skills-view"
    projection = SkillProjectionPaths(
        public=root / "public",
        custom=root / "custom",
        legacy=root / "legacy",
        integrations=root / "integrations",
    )
    for category in (
        projection.public,
        projection.custom,
        projection.legacy,
        projection.integrations,
    ):
        category.mkdir(parents=True, exist_ok=True)
    manifest_path = root / ".projection-manifest.json"
    manifest_path.write_text("{}", encoding="utf-8")
    legacy_signature = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )

    def reject_symlinked_root(command: str):
        assert "if [ -L /mnt/skills ]" in command
        return SimpleNamespace(
            stdout="",
            stderr="Refusing symlinked skills root\n",
            exit_code=2,
        )

    client = FakeClient(
        sandbox_id="sandbox-1",
        commands=FakeCommandsAPI([reject_symlinked_root]),
        files=FakeFilesAPI(
            {
                "/mnt/skills/.deerflow-projection-signature": legacy_signature.encode(),
            }
        ),
    )
    provider = _make_provider()
    provider._sandboxes["sandbox-1"] = mod.E2BSandbox(
        id="sandbox-1",
        client=client,
        home_dir="/home/user",
    )
    monkeypatch.setattr(
        provider,
        "_upload_tree",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("upload must not start after a rejected reset")),
    )

    with pytest.raises(RuntimeError, match="Failed to reset E2B skill projection"):
        provider.sync_agent_skills(
            "sandbox-1",
            thread_id="thread-1",
            user_id="user-1",
            projection=projection,
        )

    assert client.files.read_calls == []
    assert client.files.write_calls == []


def test_sync_agent_skills_leaves_no_signature_after_upload_failure(
    monkeypatch,
    tmp_path,
):
    from deerflow.skills.projection import SkillProjectionPaths

    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    root = tmp_path / "skills-view"
    projection = SkillProjectionPaths(
        public=root / "public",
        custom=root / "custom",
        legacy=root / "legacy",
        integrations=root / "integrations",
    )
    for category in (
        projection.public,
        projection.custom,
        projection.legacy,
        projection.integrations,
    ):
        category.mkdir(parents=True, exist_ok=True)
    (root / ".projection-manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    commands = FakeCommandsAPI([SimpleNamespace(stdout="SKILLS_RESET_OK\n", stderr="", exit_code=0)])
    client = FakeClient(sandbox_id="sandbox-1", commands=commands)
    provider = _make_provider()
    provider._sandboxes["sandbox-1"] = mod.E2BSandbox(
        id="sandbox-1",
        client=client,
        home_dir="/home/user",
    )
    monkeypatch.setattr(
        provider,
        "_upload_tree",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("upload failed")),
    )

    with pytest.raises(RuntimeError, match="upload failed"):
        provider.sync_agent_skills(
            "sandbox-1",
            thread_id="thread-1",
            user_id="user-1",
            projection=projection,
        )

    assert "/mnt/skills/.deerflow-projection-signature" not in client.files.store


def test_upload_tree_streams_file_contents(tmp_path):
    source = tmp_path / "large.bin"
    source.write_bytes(b"mount content")
    client = FakeClient()

    provider = _make_provider()
    provider._upload_tree(client, source, "/mnt/data", read_only=False)

    assert client.files.write_calls == [("/mnt/data/large.bin", b"mount content")]
    assert client.files.write_streamed == [True]


@pytest.mark.parametrize("replacement_content", [b"123", b"12345"], ids=["smaller", "larger"])
def test_upload_tree_rejects_file_size_changed_after_preflight(monkeypatch, tmp_path, replacement_content):
    source = tmp_path / "small.bin"
    source.write_bytes(b"1234")
    replacement = tmp_path / "replacement.bin"
    replacement.write_bytes(replacement_content)
    original_open = Path.open

    def replace_before_open(path: Path, *args, **kwargs):
        if path == source and replacement.exists():
            os.replace(replacement, source)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", replace_before_open)
    client = FakeClient()

    provider = _make_provider()
    with pytest.raises(ValueError, match="changed during upload preflight"):
        provider._upload_tree(client, source, "/mnt/data", read_only=False)

    assert client.files.write_calls == []


def test_upload_tree_rejects_oversized_file_before_upload(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_FILE_SIZE", 4)
    source = tmp_path / "large.bin"
    source.write_bytes(b"12345")
    client = FakeClient()

    provider = _make_provider()
    with pytest.raises(ValueError, match="exceeds the 4-byte file limit"):
        provider._upload_tree(client, source, "/mnt/data", read_only=False)

    assert client.files.write_calls == []


def test_upload_tree_rejects_oversized_tree_before_upload(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_FILE_SIZE", 10)
    monkeypatch.setattr(mod, "_MAX_MOUNT_TOTAL_SIZE", 8)
    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.bin").write_bytes(b"12345")
    (source / "second.bin").write_bytes(b"67890")
    client = FakeClient()

    provider = _make_provider()
    with pytest.raises(ValueError, match="exceeds the 8-byte total limit"):
        provider._upload_tree(client, source, "/mnt/data", read_only=False)

    assert client.files.write_calls == []


def test_upload_tree_rejects_excess_file_count_before_upload(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_FILES", 1)
    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    (source / "second.txt").write_text("second", encoding="utf-8")
    client = FakeClient()

    provider = _make_provider()
    with pytest.raises(ValueError, match="exceeds the 1-file limit"):
        provider._upload_tree(client, source, "/mnt/data", read_only=False)

    assert client.files.write_calls == []


def test_apply_mounts_continues_after_mount_exceeds_limit(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_FILE_SIZE", 4)
    monkeypatch.setattr(mod, "get_app_config", lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")))
    oversized = tmp_path / "oversized"
    oversized.mkdir()
    (oversized / "large.bin").write_bytes(b"12345")
    valid = tmp_path / "valid"
    valid.mkdir()
    (valid / "small.bin").write_bytes(b"1234")

    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(oversized), container_path="/mnt/oversized", read_only=False),
        SimpleNamespace(host_path=str(valid), container_path="/mnt/valid", read_only=False),
    ]
    client = FakeClient()

    provider._apply_mounts(client, user_id="user-1")

    assert client.files.write_calls == [("/mnt/valid/small.bin", b"1234")]


def test_apply_mounts_bounds_total_bytes_across_mounts(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_TOTAL_BYTES", 7)
    monkeypatch.setattr(mod, "get_app_config", lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")))
    first = tmp_path / "first"
    first.mkdir()
    (first / "first.bin").write_bytes(b"1234")
    second = tmp_path / "second"
    second.mkdir()
    (second / "second.bin").write_bytes(b"5678")

    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(first), container_path="/mnt/first", read_only=False),
        SimpleNamespace(host_path=str(second), container_path="/mnt/second", read_only=False),
    ]
    client = FakeClient()

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert client.files.write_calls == [("/mnt/first/first.bin", b"1234")]
    assert "total byte budget 7" in caplog.text
    assert "attempted_files=1" in caplog.text
    assert "attempted_bytes=4" in caplog.text


def test_apply_mounts_bounds_total_files_across_mounts(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_FILES", 1)
    monkeypatch.setattr(mod, "get_app_config", lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")))
    first = tmp_path / "first"
    first.mkdir()
    (first / "first.txt").write_text("first", encoding="utf-8")
    second = tmp_path / "second"
    second.mkdir()
    (second / "second.txt").write_text("second", encoding="utf-8")

    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(first), container_path="/mnt/first", read_only=False),
        SimpleNamespace(host_path=str(second), container_path="/mnt/second", read_only=False),
    ]
    client = FakeClient()

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert client.files.write_calls == [("/mnt/first/first.txt", b"first")]
    assert "file count cap 1" in caplog.text
    assert "attempted_files=1" in caplog.text


def test_read_only_mount_remains_read_only_when_pass_limit_stops_mid_mount(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_FILES", 1)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    source = tmp_path / "read-only"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    (source / "second.txt").write_text("second", encoding="utf-8")

    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/read-only", read_only=True),
    ]
    client = FakeClient()

    provider._apply_mounts(client, user_id="user-1")

    assert len(client.files.write_calls) == 1
    assert "chmod -R a-w /mnt/read-only" in client.commands.calls


def test_read_only_mount_is_not_chmodded_when_no_upload_starts(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_FILES", 0)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    source = tmp_path / "read-only"
    source.mkdir()
    (source / "file.txt").write_text("content", encoding="utf-8")
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/read-only", read_only=True),
    ]
    client = FakeClient()

    provider._apply_mounts(client, user_id="user-1")

    assert client.files.write_calls == []
    assert client.commands.calls == []


def test_failed_write_consumes_aggregate_upload_budget(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_TOTAL_BYTES", 4)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )

    class FailFirstWriteAPI(FakeFilesAPI):
        def write(self, path: str, content: Any) -> None:
            super().write(path, content)
            if len(self.write_calls) == 1:
                raise RuntimeError("response lost after upload")

    first = tmp_path / "first"
    first.mkdir()
    (first / "first.bin").write_bytes(b"1234")
    second = tmp_path / "second"
    second.mkdir()
    (second / "second.bin").write_bytes(b"5")
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(first), container_path="/mnt/first", read_only=False),
        SimpleNamespace(host_path=str(second), container_path="/mnt/second", read_only=False),
    ]
    client = FakeClient(files=FailFirstWriteAPI())

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert client.files.write_calls == [("/mnt/first/first.bin", b"1234")]
    assert "attempted_files=1" in caplog.text
    assert "attempted_bytes=4" in caplog.text
    assert "completed_files=0" in caplog.text
    assert "completed_bytes=0" in caplog.text


def test_apply_mounts_deadline_stops_before_next_file(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MOUNT_PASS_DEADLINE_SECONDS", 1)
    monkeypatch.setattr(mod, "get_app_config", lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")))
    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    class DeadlineFilesAPI(FakeFilesAPI):
        def write(self, path: str, content: Any) -> None:
            super().write(path, content)
            clock[0] = 2.0

    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    (source / "second.txt").write_text("second", encoding="utf-8")
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/data", read_only=False),
    ]
    client = FakeClient(files=DeadlineFilesAPI())

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert len(client.files.write_calls) == 1
    assert client.files.write_calls[0] in {
        ("/mnt/data/first.txt", b"first"),
        ("/mnt/data/second.txt", b"second"),
    }
    assert "time budget 1s" in caplog.text
    assert "attempted_files=1" in caplog.text


def test_apply_mounts_deadline_stops_directory_preflight(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MOUNT_PASS_DEADLINE_SECONDS", 1)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])
    source = tmp_path / "mount"
    source.mkdir()
    first = source / "first.txt"
    first.write_text("first", encoding="utf-8")
    second = source / "second.txt"
    second.write_text("second", encoding="utf-8")
    original_is_file = Path.is_file
    inspected: list[Path] = []

    def slow_rglob(path: Path, pattern: str):
        assert path == source
        assert pattern == "*"
        yield first
        clock[0] = 2.0
        yield second

    def record_is_file(path: Path) -> bool:
        inspected.append(path)
        return original_is_file(path)

    monkeypatch.setattr(Path, "rglob", slow_rglob)
    monkeypatch.setattr(Path, "is_file", record_is_file)
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/data", read_only=False),
    ]
    client = FakeClient()

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert first in inspected
    assert second not in inspected
    assert client.files.write_calls == []
    assert "time budget 1s" in caplog.text


def test_apply_mounts_deadline_stops_before_next_mount_preflight(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MOUNT_PASS_DEADLINE_SECONDS", 1)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    class DeadlineFilesAPI(FakeFilesAPI):
        def write(self, path: str, content: Any) -> None:
            super().write(path, content)
            clock[0] = 2.0

    first = tmp_path / "first"
    first.mkdir()
    (first / "first.txt").write_text("first", encoding="utf-8")
    second = tmp_path / "second"
    second.mkdir()
    (second / "second.txt").write_text("second", encoding="utf-8")
    original_is_file = Path.is_file
    inspected: list[Path] = []

    def record_is_file(path: Path) -> bool:
        inspected.append(path)
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_file", record_is_file)
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(first), container_path="/mnt/first", read_only=False),
        SimpleNamespace(host_path=str(second), container_path="/mnt/second", read_only=False),
    ]
    client = FakeClient(files=DeadlineFilesAPI())

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert first in inspected
    assert second not in inspected
    assert client.files.write_calls == [("/mnt/first/first.txt", b"first")]
    assert "time budget 1s" in caplog.text


def test_apply_mounts_deadline_defaults_to_120_when_not_configured(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    class DeadlineFilesAPI(FakeFilesAPI):
        def write(self, path: str, content: Any) -> None:
            super().write(path, content)
            clock[0] = 121.0

    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    (source / "second.txt").write_text("second", encoding="utf-8")
    provider = _make_provider()
    assert "mount_upload_deadline_seconds" not in provider._config
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/data", read_only=False),
    ]
    client = FakeClient(files=DeadlineFilesAPI())

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert len(client.files.write_calls) == 1
    assert "time budget 120s" in caplog.text


def test_apply_mounts_deadline_uses_configured_value(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    class DeadlineFilesAPI(FakeFilesAPI):
        def write(self, path: str, content: Any) -> None:
            super().write(path, content)
            clock[0] = 61.0

    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    (source / "second.txt").write_text("second", encoding="utf-8")
    provider = _make_provider()
    provider._config["mount_upload_deadline_seconds"] = 60
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/data", read_only=False),
    ]
    client = FakeClient(files=DeadlineFilesAPI())

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert len(client.files.write_calls) == 1
    assert "time budget 60s" in caplog.text


@pytest.mark.parametrize(
    "raw,expected",
    [
        (0, 1),
        (-5, 1),
        (-100, 1),
        (None, 120),
        ("120s", 120),
        ("abc", 120),
        (float("inf"), 120),
    ],
    ids=["zero", "negative", "large_negative", "none", "suffix", "alpha", "infinity"],
)
def test_load_config_clamps_invalid_mount_upload_deadline(monkeypatch, caplog, raw, expected):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")

    class FakeConfig:
        skills = SimpleNamespace(container_path="/mnt/skills")
        sandbox = SimpleNamespace(
            model_extra={"mount_upload_deadline_seconds": raw},
            api_key="test-key",
            template=None,
            image=None,
            domain=None,
            home_dir=None,
            idle_timeout=None,
            replicas=None,
            overflow_policy=None,
            acquire_timeout=None,
            burst_limit=None,
            mounts=[],
            environment=None,
            ownership=None,
            mount_upload_deadline_seconds=raw,
        )

    monkeypatch.setattr(mod, "get_app_config", lambda: FakeConfig())
    provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
    with caplog.at_level("WARNING"):
        config = provider._load_config()
    assert config["mount_upload_deadline_seconds"] == expected
    if raw is None:
        assert "clamping" not in caplog.text
    else:
        assert "mount_upload_deadline_seconds" in caplog.text


def test_load_config_custom_mount_upload_deadline_flows_to_apply_mounts(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    class DeadlineFilesAPI(FakeFilesAPI):
        def write(self, path: str, content: Any) -> None:
            super().write(path, content)
            clock[0] = 61.0

    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    (source / "second.txt").write_text("second", encoding="utf-8")

    class FakeConfig:
        sandbox = SimpleNamespace(
            model_extra={"mount_upload_deadline_seconds": 60},
            api_key="test-key",
            template=None,
            image=None,
            domain=None,
            home_dir=None,
            idle_timeout=None,
            replicas=None,
            overflow_policy=None,
            acquire_timeout=None,
            burst_limit=None,
            mounts=[SimpleNamespace(host_path=str(source), container_path="/mnt/data", read_only=False)],
            environment=None,
            ownership=None,
            mount_upload_deadline_seconds=60,
        )
        skills = SimpleNamespace(container_path="/mnt/skills")

    monkeypatch.setattr(mod, "get_app_config", lambda: FakeConfig())
    provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
    provider._config = provider._load_config()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    client = FakeClient(files=DeadlineFilesAPI())

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert provider._config["mount_upload_deadline_seconds"] == 60
    assert len(client.files.write_calls) == 1
    assert "time budget 60s" in caplog.text


def test_apply_mounts_deadline_reason_shows_configured_value(monkeypatch, tmp_path, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    class DeadlineFilesAPI(FakeFilesAPI):
        def write(self, path: str, content: Any) -> None:
            super().write(path, content)
            clock[0] = 200.0

    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    (source / "second.txt").write_text("second", encoding="utf-8")
    provider = _make_provider()
    provider._config["mount_upload_deadline_seconds"] = 180
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/data", read_only=False),
    ]
    client = FakeClient(files=DeadlineFilesAPI())

    with caplog.at_level("WARNING"):
        provider._apply_mounts(client, user_id="user-1")

    assert len(client.files.write_calls) == 1
    assert "time budget 180s" in caplog.text
    assert "attempted_files=1" in caplog.text


def test_apply_mounts_returns_result_on_success(monkeypatch, tmp_path):
    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    (source / "second.txt").write_text("second", encoding="utf-8")
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/data", read_only=False),
    ]

    result = provider._apply_mounts(FakeClient(), user_id="user-1")

    assert result.truncated is False
    assert result.reason is None
    assert result.completed_files == 2
    assert result.completed_bytes == 11
    assert result.attempted_files == 2
    assert result.attempted_bytes == 11


def test_apply_mounts_returns_truncated_result_on_deadline(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    clock = [0.0]
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock[0])

    class DeadlineFilesAPI(FakeFilesAPI):
        def write(self, path: str, content: Any) -> None:
            super().write(path, content)
            clock[0] = 2.0

    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    (source / "second.txt").write_text("second", encoding="utf-8")
    provider = _make_provider()
    provider._config["mount_upload_deadline_seconds"] = 1
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/data", read_only=False),
    ]

    result = provider._apply_mounts(FakeClient(files=DeadlineFilesAPI()), user_id="user-1")

    assert result.truncated is True
    assert result.reason == "time budget 1s"
    assert result.completed_files <= result.attempted_files


def test_apply_mounts_returns_truncated_result_on_file_count(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_FILES", 1)
    first = tmp_path / "first"
    first.mkdir()
    (first / "first.txt").write_text("first", encoding="utf-8")
    second = tmp_path / "second"
    second.mkdir()
    (second / "second.txt").write_text("second", encoding="utf-8")
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(first), container_path="/mnt/first", read_only=False),
        SimpleNamespace(host_path=str(second), container_path="/mnt/second", read_only=False),
    ]

    result = provider._apply_mounts(FakeClient(), user_id="user-1")

    assert result.truncated is True
    assert result.reason is not None
    assert "file count cap" in result.reason


def test_apply_mounts_returns_truncated_result_on_byte_budget(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_TOTAL_BYTES", 7)
    first = tmp_path / "first"
    first.mkdir()
    (first / "first.bin").write_bytes(b"1234")
    second = tmp_path / "second"
    second.mkdir()
    (second / "second.bin").write_bytes(b"5678")
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(first), container_path="/mnt/first", read_only=False),
        SimpleNamespace(host_path=str(second), container_path="/mnt/second", read_only=False),
    ]

    result = provider._apply_mounts(FakeClient(), user_id="user-1")

    assert result.truncated is True
    assert result.reason is not None
    assert "byte budget" in result.reason


def test_apply_mounts_non_limit_failure_is_not_reported_as_truncation(monkeypatch, tmp_path):
    class FailWriteAPI(FakeFilesAPI):
        def write(self, path: str, content: Any) -> None:
            raise RuntimeError("SDK write failed")

    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_text("first", encoding="utf-8")
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(source), container_path="/mnt/data", read_only=False),
    ]

    result = provider._apply_mounts(FakeClient(files=FailWriteAPI()), user_id="user-1")

    assert result.truncated is False
    assert result.reason is None


def test_apply_mounts_missing_host_path_is_not_reported_as_truncation(monkeypatch, tmp_path):
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(tmp_path / "nonexistent"), container_path="/mnt/data", read_only=False),
    ]

    result = provider._apply_mounts(FakeClient(), user_id="user-1")

    assert result.truncated is False
    assert result.reason is None
    assert result.attempted_files == 0


def test_create_sandbox_stores_mount_result_on_sandbox(monkeypatch):
    provider = _make_provider()
    _install_fake_sdk(monkeypatch, provider)
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id, _thread_id=None: [])
    provider._config["mounts"] = []

    sandbox_id = provider._create_sandbox("t1", user_id="u1")
    sandbox = provider.get(sandbox_id)

    assert sandbox is not None
    assert sandbox.mount_upload_result is not None
    assert sandbox.mount_upload_result.truncated is False
    assert sandbox.mount_upload_result.reason is None


def test_mount_result_survives_warm_pool_reclaim(monkeypatch):
    provider = _make_provider()
    _install_fake_sdk(monkeypatch, provider)
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id, _thread_id=None: [])
    provider._config["mounts"] = []

    sandbox_id = provider._create_sandbox("t1", user_id="u1")
    sandbox = provider.get(sandbox_id)
    assert sandbox is not None
    original_result = sandbox.mount_upload_result
    assert original_result is not None

    provider.release(sandbox_id)
    reclaimed_id = provider.acquire("t1", user_id="u1")
    reclaimed_sandbox = provider.get(reclaimed_id)

    assert reclaimed_id == sandbox_id
    assert reclaimed_sandbox is not None
    assert reclaimed_sandbox.mount_upload_result == original_result


def test_skill_projection_and_configured_mount_share_upload_budget(monkeypatch, tmp_path):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_FILES", 1)
    monkeypatch.setattr(mod, "get_app_config", lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")))
    projection = tmp_path / "projection"
    projection.mkdir()
    (projection / "SKILL.md").write_text("skill", encoding="utf-8")
    configured = tmp_path / "configured"
    configured.mkdir()
    (configured / "notes.txt").write_text("notes", encoding="utf-8")

    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda _user_id: [(projection, "/mnt/skills/public", True)])
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(configured), container_path="/mnt/configured", read_only=False),
    ]
    client = FakeClient()

    provider._apply_mounts(client, user_id="user-1")

    assert client.files.write_calls == [("/mnt/skills/public/SKILL.md", b"skill")]


def test_upload_tree_logs_upload_summary(caplog, tmp_path):
    source = tmp_path / "mount"
    source.mkdir()
    (source / "first.txt").write_bytes(b"123")
    (source / "second.txt").write_bytes(b"4567")
    client = FakeClient()

    provider = _make_provider()
    with caplog.at_level("INFO"):
        provider._upload_tree(client, source, "/mnt/data", read_only=False)

    assert "source=" in caplog.text
    assert "destination=/mnt/data" in caplog.text
    assert "files=2" in caplog.text
    assert "bytes=7" in caplog.text
    assert "elapsed_ms=" in caplog.text


def test_skill_projection_mounts_swallows_projection_failure(monkeypatch):
    """``_skill_projection_mounts`` must not raise — a projection failure used
    to propagate out of ``_apply_mounts`` before the configured-mounts loop
    ran, dropping the operator's own configured mounts as collateral (#4107
    review)."""
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")

    config = SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills"))
    monkeypatch.setattr(mod, "get_app_config", lambda: config)
    monkeypatch.setattr(
        "deerflow.skills.projection.ensure_skill_projections",
        lambda storage: (_ for _ in ()).throw(RuntimeError("simulated projection failure")),
    )

    provider = _make_provider()

    assert provider._skill_projection_mounts("user-1") == []


def test_apply_mounts_keeps_configured_mounts_when_projection_fails(monkeypatch, tmp_path):
    """End-to-end: a skills-projection failure must not drop the operator's
    own configured mounts too — the two mount sources are independent."""
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")

    host_dir = tmp_path / "operator-mount"
    host_dir.mkdir()
    (host_dir / "notes.txt").write_text("hello", encoding="utf-8")

    config = SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills"))
    monkeypatch.setattr(mod, "get_app_config", lambda: config)
    monkeypatch.setattr(
        "deerflow.skills.projection.ensure_skill_projections",
        lambda storage: (_ for _ in ()).throw(RuntimeError("simulated projection failure")),
    )

    provider = _make_provider()
    provider._config["mounts"] = [
        SimpleNamespace(host_path=str(host_dir), container_path="/mnt/operator", read_only=True),
    ]

    client = FakeClient()
    provider._apply_mounts(client, user_id="user-1")

    uploaded_paths = {path for path, _content in client.files.write_calls}
    assert "/mnt/operator/notes.txt" in uploaded_paths


def _make_sandbox(client: FakeClient, *, sandbox_id: str | None = None) -> Any:
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox")
    return mod.E2BSandbox(
        id=sandbox_id or client.sandbox_id,
        client=client,
        home_dir="/home/user",
    )


def test_thread_key_includes_the_provider_skills_root():
    p = _make_provider()
    assert p._thread_key("t1", "u1") == ("u1", "t1", "/mnt/skills")


def test_sandbox_id_falls_back_when_client_id_is_none():
    client = FakeClient(sandbox_id=None)
    sandbox = _make_sandbox(client, sandbox_id="fallback-id")

    assert sandbox.sandbox_id == "fallback-id"


def test_stable_seed_is_deterministic_and_user_scoped():
    p = _make_provider()
    custom_root = _make_provider(skills_container_path="/custom-skills")
    s_a = p._stable_seed("t1", "u1")
    s_b = p._stable_seed("t1", "u1")
    s_other_user = p._stable_seed("t1", "u2")
    s_other_thread = p._stable_seed("t2", "u1")
    assert s_a == s_b
    assert s_a != s_other_user
    assert s_a != s_other_thread
    assert s_a != custom_root._stable_seed("t1", "u1")


def test_is_sandbox_gone_error_matches_known_signatures():
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox")
    f = mod._is_sandbox_gone_error
    assert f(RuntimeError("Paused sandbox abcdef not found"))
    assert f(Exception("The sandbox was not found: due to timeout"))
    assert f(Exception("sandbox not found"))
    # Unrelated errors must not flip the dead flag.
    assert not f(Exception("Connection reset by peer"))
    assert not f(ValueError("invalid path"))


def test_execute_command_marks_dead_on_sandbox_gone_error():
    client = FakeClient(commands=FakeCommandsAPI([FakeCommandsAPI.GONE]))
    sb = _make_sandbox(client)
    out = sb.execute_command("echo hi")
    assert "Error: " in out and "sandbox was not found" in out
    assert sb.is_dead is True
    out2 = sb.execute_command("echo again")
    assert "reaped" in out2.lower()
    assert client.commands.calls == ["echo hi"]


def test_execute_command_returns_stdout_on_success():
    client = FakeClient(commands=FakeCommandsAPI([SimpleNamespace(stdout="hello\n", stderr="", exit_code=0)]))
    sb = _make_sandbox(client)
    assert sb.execute_command("printf hello").rstrip() == "hello"
    assert sb.is_dead is False


def _raise_exit(stdout: str, stderr: str, exit_code: int):
    """The real SDK raises ``CommandExitException`` on a nonzero exit; it
    never returns a result with ``exit_code != 0``."""

    def run(_cmd: str) -> Any:
        raise CommandExitException(stderr=stderr, stdout=stdout, exit_code=exit_code, error=f"exit status {exit_code}")

    return run


def test_execute_command_appends_exit_marker_when_failure_has_output():
    """LocalSandbox parity: a nonzero exit must survive in the output text
    even when the command produced output, so evidence consumers (acceptance
    checklist) recover the actual shell status."""
    client = FakeClient(commands=FakeCommandsAPI([_raise_exit("5 passed, 1 error\n", "", 1)]))
    sb = _make_sandbox(client)
    assert sb.execute_command("make test") == "5 passed, 1 error\n\nExit Code: 1"


def test_execute_command_keeps_stdout_and_stderr_on_nonzero_exit():
    client = FakeClient(commands=FakeCommandsAPI([_raise_exit("12 passed\n", "coverage below 80%\n", 2)]))
    sb = _make_sandbox(client)
    assert sb.execute_command("pytest -q") == "12 passed\n\ncoverage below 80%\n\nExit Code: 2"
    assert sb.is_dead is False


def test_execute_command_reports_exit_code_when_failure_has_no_output():
    client = FakeClient(commands=FakeCommandsAPI([_raise_exit("", "", 1)]))
    sb = _make_sandbox(client)
    assert sb.execute_command("false") == "Command exited with code 1"


def test_execute_command_nonzero_exit_mentioning_not_found_does_not_mark_dead():
    """A command's own stderr can contain "sandbox not found"; that is a failed
    command, not a reaped VM."""
    client = FakeClient(commands=FakeCommandsAPI([_raise_exit("", "error: sandbox not found\n", 1)]))
    sb = _make_sandbox(client)
    assert sb.execute_command("mytool status") == "error: sandbox not found\n\nExit Code: 1"
    assert sb.is_dead is False


def test_execute_command_nonzero_exit_is_harvested_as_error():
    """End-to-end with the real executor harvest. ``tests/conftest.py`` mocks
    ``deerflow.subagents.executor``, so it is loaded under a unique name."""
    path = Path(__file__).parents[1] / "packages/harness/deerflow/subagents/executor.py"
    spec = importlib.util.spec_from_file_location("_e2b_exit_marker_executor", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    try:
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        from deerflow.subagents import acceptance_checks

        client = FakeClient(commands=FakeCommandsAPI([_raise_exit("12 passed\n", "coverage below 80%\n", 1)]))
        out = _make_sandbox(client).execute_command("pytest -q")

        cmd = "pytest -q"
        ai = AIMessage(content="", tool_calls=[{"name": "bash", "args": {"command": cmd}, "id": "tc-1", "type": "tool_call"}])
        tm = ToolMessage(content=out, tool_call_id="tc-1", name="bash")
        executions = module._harvest_bash_executions({"messages": [HumanMessage(content="task"), ai, tm]})
        assert executions, "harvest returned no bash executions"
        for entry in executions:
            entry["shell_persistent"] = False
        assert executions[-1]["status"] == "error"
        assert executions[-1]["status_marker"] == "Exit Code: 1"
        assert acceptance_checks._check_tests_passed_leaf(cmd, executions)["holds"] is False
    finally:
        sys.modules.pop(spec.name, None)
        shutdown = getattr(module, "_shutdown_isolated_subagent_loop", None)
        if shutdown is not None:
            shutdown()


def test_execute_command_does_not_mark_dead_on_unrelated_error():

    def boom(_cmd: str, **kwargs) -> Any:
        raise RuntimeError("Connection reset by peer")

    client = FakeClient(commands=FakeCommandsAPI([boom]))
    sb = _make_sandbox(client)
    out = sb.execute_command("echo hi")
    assert "Error" in out
    assert sb.is_dead is False


def test_execute_command_timeout_appends_exit_marker():
    """A command deadline is a shell outcome, not a provider hiccup: the result
    must end with the same ``Exit Code: 124`` marker Local/AIO/Tenki emit on
    timeout, so the acceptance-checklist harvest recovers the real status
    (#6847)."""

    def slow(_cmd: str, **kwargs) -> Any:
        raise TimeoutException("deadline exceeded")

    client = FakeClient(commands=FakeCommandsAPI([slow]))
    sb = _make_sandbox(client)
    out = sb.execute_command("sleep 9999", timeout=5)
    assert out == "Error: command timed out\nExit Code: 124"
    assert sb.is_dead is False


def test_execute_command_forwards_env_and_timeout_to_commands_run():
    """execute_command(env=..., timeout=...) routes env as ``envs`` and the
    timeout through to ``commands.run`` so request-scoped secrets (#3861) reach
    the e2b subprocess without entering the command string. Regression for the
    signature mismatch that broke bash for every e2b user."""
    commands = MagicMock()
    commands.run.return_value = SimpleNamespace(stdout="ok\n", stderr="", exit_code=0)
    client = FakeClient(commands=commands)
    sb = _make_sandbox(client)

    out = sb.execute_command("echo $TOK", env={"TOK": "secret-v"}, timeout=120)

    assert out.rstrip() == "ok"
    args, kwargs = commands.run.call_args
    assert args == ("echo $TOK",)
    assert kwargs["envs"] == {"TOK": "secret-v"}
    assert kwargs["timeout"] == 120
    # The secret must not be smuggled into the command string.
    assert "secret-v" not in args[0]


def test_execute_command_env_none_passes_no_envs_kwarg():
    """env=None is fully backward-compatible — ``commands.run`` is called with no
    ``envs``/``timeout`` kwargs, so existing (non-secret) callers are unaffected."""
    commands = MagicMock()
    commands.run.return_value = SimpleNamespace(stdout="ok\n", stderr="", exit_code=0)
    client = FakeClient(commands=commands)
    sb = _make_sandbox(client)

    sb.execute_command("echo hi")

    _, kwargs = commands.run.call_args
    assert "envs" not in kwargs
    assert "timeout" not in kwargs


def test_execute_command_forwards_env_as_envs():
    """Per-call ``env`` reaches the e2b SDK as ``envs`` so secrets like
    ``GITHUB_TOKEN`` are scoped to a single command without mutating shared
    state. Mirrors the local/AIO sandboxes' overlay contract.
    """
    client = FakeClient(commands=FakeCommandsAPI([SimpleNamespace(stdout="ok", stderr="", exit_code=0)]))
    sb = _make_sandbox(client)
    sb.execute_command("gh pr create", env={"GH_TOKEN": "tok-123"})
    assert client.commands.envs == [{"GH_TOKEN": "tok-123"}]


def test_execute_command_rejects_invalid_env_key():
    client = FakeClient(commands=FakeCommandsAPI([]))
    sb = _make_sandbox(client)
    with pytest.raises(ValueError, match="extra_env key"):
        sb.execute_command("echo hi", env={"X;rm -rf /;Y": "v"})
    # The SDK was never reached — validation happens before commands.run.
    assert client.commands.calls == []


def test_ping_returns_false_when_sandbox_gone():
    client = FakeClient(commands=FakeCommandsAPI([FakeCommandsAPI.GONE]))
    sb = _make_sandbox(client)
    assert sb.ping() is False
    assert sb.is_dead is True


def test_ping_returns_true_on_unknown_error():
    def boom(_cmd: str) -> Any:
        raise RuntimeError("upstream timeout")

    client = FakeClient(commands=FakeCommandsAPI([boom]))
    sb = _make_sandbox(client)
    assert sb.ping() is True
    assert sb.is_dead is False


def test_client_alive_true_for_healthy_client():
    p = _make_provider()
    client = FakeClient()
    assert p._client_alive(client) is True
    assert client.commands.calls == ["true"]


def test_client_alive_false_when_sandbox_gone():
    p = _make_provider()
    client = FakeClient(commands=FakeCommandsAPI([FakeCommandsAPI.GONE]))
    assert p._client_alive(client) is False


def test_client_alive_treats_unknown_errors_as_alive():
    p = _make_provider()

    def boom(_cmd: str) -> Any:
        raise RuntimeError("flaky network")

    client = FakeClient(commands=FakeCommandsAPI([boom]))
    assert p._client_alive(client) is True


def test_safe_close_client_swallows_close_failures():
    p = _make_provider()

    class BadCloseClient:
        def close(self) -> None:
            raise RuntimeError("boom")

    p._safe_close_client(BadCloseClient())
    p._safe_close_client(None)


def test_kill_and_close_invokes_kill_and_close_in_order():
    p = _make_provider()
    client = FakeClient()
    sb = _make_sandbox(client)
    p._kill_and_close(sb)
    assert client.killed is True


def test_kill_and_close_swallows_kill_exceptions():
    p = _make_provider()
    client = FakeClient()
    sb = _make_sandbox(client)

    def explode():
        raise RuntimeError("already gone")

    client.kill = explode
    p._kill_and_close(sb)
    assert "fake-sb-1" not in p._owned_sandbox_ids
    assert p._ownership.owner("fake-sb-1") is None


def test_kill_and_close_skips_peer_owned_sandbox():
    p = _make_provider()
    client = FakeClient(sandbox_id="peer-owned")
    sandbox = _make_sandbox(client, sandbox_id="peer-owned")
    p._ownership = FakeOwnershipStore(
        {"peer-owned": ("owner-peer", "own")},
        owner_id=p._owner_id,
    )

    p._kill_and_close(sandbox)

    assert client.killed is False
    assert client.closed is True
    assert p._ownership.owner("peer-owned") == "owner-peer"


def test_startup_reconciliation_runs_in_background_without_blocking_caller(monkeypatch):
    p = _make_provider()
    entered = threading.Event()
    release = threading.Event()

    def reconcile():
        entered.set()
        assert release.wait(timeout=10)

    monkeypatch.setattr(p, "_reconcile_remote_sandboxes", reconcile)

    started = time.monotonic()
    p._start_maintenance_threads()
    elapsed = time.monotonic() - started

    assert entered.wait(timeout=10)
    assert elapsed < 0.5

    release.set()
    p._maintenance_stop.set()
    for thread in (p._lease_thread, p._reconcile_thread):
        assert thread is not None
        thread.join(timeout=2)


def test_refresh_owned_leases_reclaims_lapsed_lease():
    p = _make_provider()
    client = FakeClient(sandbox_id="sb-lapsed")
    sandbox = _make_sandbox(client, sandbox_id="sb-lapsed")
    p._sandboxes["sb-lapsed"] = sandbox
    p._thread_sandboxes[p._thread_key("t1", "u1")] = "sb-lapsed"
    p._owned_sandbox_ids.add("sb-lapsed")

    p._refresh_owned_leases()

    assert p._ownership.owner("sb-lapsed") == p._owner_id
    assert p.get("sb-lapsed") is sandbox
    assert client.closed is False


def test_refresh_owned_leases_forgets_peer_owned_sandbox():
    p = _make_provider()
    client = FakeClient(sandbox_id="sb-lost")
    sandbox = _make_sandbox(client, sandbox_id="sb-lost")
    p._sandboxes["sb-lost"] = sandbox
    key = p._thread_key("t1", "u1")
    p._thread_sandboxes[key] = "sb-lost"
    p._owned_sandbox_ids.add("sb-lost")
    p._ownership = FakeOwnershipStore(
        {"sb-lost": ("owner-peer", "own")},
        owner_id=p._owner_id,
    )

    p._refresh_owned_leases()

    assert p.get("sb-lost") is None
    assert key not in p._thread_sandboxes
    assert "sb-lost" not in p._owned_sandbox_ids
    assert client.closed is True


def test_reuse_in_process_sandbox_returns_cached_id_on_healthy_reuse():
    p = _make_provider()
    client = FakeClient()
    sb = _make_sandbox(client, sandbox_id="sb-1")
    p._sandboxes["sb-1"] = sb
    p._thread_sandboxes[p._thread_key("t1", "u1")] = "sb-1"

    sid = p._reuse_in_process_sandbox("t1", user_id="u1")
    assert sid == "sb-1"
    assert client.timeouts_set, "expected set_timeout to be called on reuse"


def test_reuse_in_process_sandbox_evicts_dead_sandbox():
    p = _make_provider()
    client = FakeClient(commands=FakeCommandsAPI([FakeCommandsAPI.GONE]))
    sb = _make_sandbox(client, sandbox_id="sb-dead")
    sb._dead = True
    p._sandboxes["sb-dead"] = sb
    key = p._thread_key("t1", "u1")
    p._thread_sandboxes[key] = "sb-dead"

    sid = p._reuse_in_process_sandbox("t1", user_id="u1")
    assert sid is None
    assert "sb-dead" not in p._sandboxes
    assert key not in p._thread_sandboxes


def test_reuse_in_process_sandbox_evicts_when_ping_fails():
    p = _make_provider()
    client = FakeClient(commands=FakeCommandsAPI([FakeCommandsAPI.GONE]))
    sb = _make_sandbox(client, sandbox_id="sb-stale")
    p._sandboxes["sb-stale"] = sb
    p._thread_sandboxes[p._thread_key("t1", "u1")] = "sb-stale"

    sid = p._reuse_in_process_sandbox("t1", user_id="u1")
    assert sid is None
    assert sb.is_dead is True
    assert "sb-stale" not in p._sandboxes


def test_reuse_in_process_sandbox_cleans_dangling_mapping():
    p = _make_provider()
    key = p._thread_key("t1", "u1")
    p._thread_sandboxes[key] = "ghost"
    sid = p._reuse_in_process_sandbox("t1", user_id="u1")
    assert sid is None
    assert key not in p._thread_sandboxes


def test_reuse_in_process_sandbox_returns_none_when_no_mapping():
    p = _make_provider()
    assert p._reuse_in_process_sandbox("t-x", user_id="u-x") is None


def test_reclaim_warm_pool_sandbox_happy_path(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    seed = p._stable_seed("t1", "u1")
    p._warm_pool["sb-warm"] = (seed, 12345.0)

    sid = p._reclaim_warm_pool_sandbox("t1", user_id="u1")
    assert sid == "sb-warm"
    assert "sb-warm" in p._sandboxes
    assert p._thread_sandboxes[p._thread_key("t1", "u1")] == "sb-warm"
    assert "sb-warm" not in p._warm_pool
    assert [c[0] for c in fake_cls.connect_calls] == ["sb-warm"]


def test_reclaim_warm_pool_sandbox_drops_dead_entry(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(
        sandbox_id="sb-zombie",
        commands=FakeCommandsAPI([FakeCommandsAPI.GONE]),
    )
    fake_cls.connect_factory = lambda _sid, **_kw: client
    seed = p._stable_seed("t1", "u1")
    p._warm_pool["sb-zombie"] = (seed, 12345.0)

    sid = p._reclaim_warm_pool_sandbox("t1", user_id="u1")
    assert sid is None
    assert "sb-zombie" not in p._sandboxes
    assert "sb-zombie" not in p._warm_pool
    assert client.closed is True


def test_reclaim_warm_pool_sandbox_handles_reconnect_exception(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)

    def boom(sid, **kw):
        raise RuntimeError("404 Not Found")

    fake_cls.connect_factory = boom
    seed = p._stable_seed("t1", "u1")
    p._warm_pool["sb-broken"] = (seed, 12345.0)

    sid = p._reclaim_warm_pool_sandbox("t1", user_id="u1")
    assert sid is None
    assert "sb-broken" not in p._warm_pool


def test_reclaim_warm_pool_sandbox_with_missing_sandbox_frees_slot(monkeypatch):
    """Reclaiming a confirmed-missing warm sandbox frees the transition slot (#6540).

    ``Sandbox.connect`` raising a trusted not-found error is a confirmed-gone
    result: it must not leave an eviction tombstone behind that pins the
    transitioning slot forever.
    """
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)

    def missing_sandbox(_sid, **_kw):
        raise RuntimeError(FakeCommandsAPI.NOT_FOUND_MSG)

    fake_cls.connect_factory = missing_sandbox
    seed = p._stable_seed("t1", "u1")
    p._warm_pool["sb-gone"] = (seed, 12345.0)

    assert p._reclaim_warm_pool_sandbox("t1", user_id="u1") is None
    assert "sb-gone" not in p._warm_pool
    assert p._eviction_tombstones == set()
    assert p._remote_ops_in_progress == set()
    assert p._transitioning_slots == 0


def test_acquire_discards_warm_sandbox_when_bootstrap_fails(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    warm_client = FakeClient(
        sandbox_id="sb-warm",
        commands=FakeCommandsAPI(
            [
                SimpleNamespace(stdout="ok", stderr="", exit_code=0),
                SimpleNamespace(stdout="", stderr="permission denied", exit_code=1),
            ]
        ),
    )
    fresh_client = FakeClient(sandbox_id="sb-fresh")
    fake_cls.connect_factory = lambda _sid, **_kw: warm_client
    fake_cls.create_factory = lambda **_kw: fresh_client
    p._warm_pool["sb-warm"] = (p._stable_seed("t1", "u1"), 12345.0)

    assert p.acquire("t1", user_id="u1") == "sb-fresh"
    assert warm_client.killed is True
    assert warm_client.closed is True
    assert p.get("sb-warm") is None


def test_reclaim_warm_pool_sandbox_returns_none_on_seed_mismatch(monkeypatch):
    p = _make_provider()
    _install_fake_sdk(monkeypatch, p)
    p._warm_pool["sb-other"] = ("some-other-seed", 12345.0)
    assert p._reclaim_warm_pool_sandbox("t1", user_id="u1") is None
    # The unrelated entry must remain untouched.
    assert "sb-other" in p._warm_pool


def _assert_lease_dropped(p, sandbox_id: str) -> None:
    assert sandbox_id not in p._owned_sandbox_ids
    assert p._ownership.owner(sandbox_id) is None
    # The renewer re-claims a lapsed lease it still tracks, so a single
    # leftover ID would hold the shared lease until shutdown.
    p._refresh_owned_leases()
    assert sandbox_id not in p._owned_sandbox_ids
    assert p._ownership.owner(sandbox_id) is None


@pytest.mark.parametrize("dead_signal", ["is_dead", "ping"])
def test_acquire_releases_lease_of_dead_in_process_sandbox(monkeypatch, tmp_path, dead_signal):
    _setup_paths(monkeypatch, tmp_path)
    p = _make_provider()
    _install_fake_sdk(monkeypatch, p)
    dead_id = p.acquire("t1", user_id="u1")
    assert p._ownership.owner(dead_id) == p._owner_id
    if dead_signal == "is_dead":
        p._sandboxes[dead_id]._dead = True
    else:
        p._sandboxes[dead_id].client.commands = FakeCommandsAPI([FakeCommandsAPI.GONE])

    fresh_id = p.acquire("t1", user_id="u1")

    assert fresh_id != dead_id
    _assert_lease_dropped(p, dead_id)
    assert p._ownership.owner(fresh_id) == p._owner_id
    assert fresh_id in p._owned_sandbox_ids


def test_acquire_releases_lease_of_reaped_warm_pool_sandbox(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    dead_id = p.acquire("t1", user_id="u1")
    p.release(dead_id)
    assert dead_id in p._warm_pool
    assert p._ownership.owner(dead_id) == p._owner_id

    def missing_sandbox(_sid, **_kw):
        raise RuntimeError(FakeCommandsAPI.NOT_FOUND_MSG)

    fake_cls.connect_factory = missing_sandbox

    fresh_id = p.acquire("t1", user_id="u1")

    assert fresh_id != dead_id
    _assert_lease_dropped(p, dead_id)
    assert p._ownership.owner(fresh_id) == p._owner_id
    assert p._transitioning_slots == 0


def _transient_error(*_args, **_kwargs):
    # Not one of the trusted gone signatures: the VM may still be alive.
    raise RuntimeError("connection reset by peer")


def test_acquire_keeps_lease_when_in_process_ping_fails_transiently(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    p = _make_provider()
    _install_fake_sdk(monkeypatch, p)
    sandbox_id = p.acquire("t1", user_id="u1")
    p._sandboxes[sandbox_id].client.commands = FakeCommandsAPI([_transient_error])

    assert p.acquire("t1", user_id="u1") == sandbox_id
    assert sandbox_id in p._owned_sandbox_ids
    assert p._ownership.owner(sandbox_id) == p._owner_id


def test_acquire_keeps_lease_when_warm_pool_reconnect_fails_transiently(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    warm_id = p.acquire("t1", user_id="u1")
    p.release(warm_id)
    fake_cls.connect_factory = _transient_error

    fresh_id = p.acquire("t1", user_id="u1")

    assert fresh_id != warm_id
    assert warm_id not in p._warm_pool
    assert warm_id in p._owned_sandbox_ids
    assert p._ownership.owner(warm_id) == p._owner_id
    # Eviction releases the lease once the VM's state is known.
    assert warm_id in p._eviction_tombstones


def test_dead_sandbox_lease_release_failure_does_not_block_rebuild(monkeypatch, tmp_path):
    from deerflow.sandbox.ownership import OwnershipBackendError

    _setup_paths(monkeypatch, tmp_path)
    p = _make_provider()
    _install_fake_sdk(monkeypatch, p)
    dead_id = p.acquire("t1", user_id="u1")
    p._sandboxes[dead_id]._dead = True

    def unavailable(_sid):
        raise OwnershipBackendError("redis down")

    monkeypatch.setattr(p._ownership, "release", unavailable)

    fresh_id = p.acquire("t1", user_id="u1")

    assert fresh_id != dead_id
    # Without a renewer the shared lease expires on its own TTL.
    assert dead_id not in p._owned_sandbox_ids


class _FakePaginator:
    """Mirror of e2b SDK's ``SandboxPaginator``: items via ``next_items``."""

    def __init__(self, pages: list[list[Any]]) -> None:
        self._pages = list(pages)
        self.has_next = bool(self._pages)
        self.calls = 0

    def next_items(self) -> list[Any]:
        self.calls += 1
        if not self._pages:
            self.has_next = False
            return []
        page = self._pages.pop(0)
        self.has_next = bool(self._pages)
        return page


def _info(
    sandbox_id: str,
    user_id: str,
    thread_id: str,
    *,
    skills_container_path: str = "/mnt/skills",
):
    return SimpleNamespace(
        sandbox_id=sandbox_id,
        metadata={
            "deer_flow_provider": "e2b_sandbox_provider",
            "deer_flow_user": user_id,
            "deer_flow_thread": thread_id,
            "deer_flow_skills_root": skills_container_path,
        },
    )


def test_discover_remote_sandbox_rejects_a_different_skills_root(monkeypatch):
    p = _make_provider(skills_container_path="/custom-skills")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info("sb-old-root", "u1", "t1")]

    assert p._discover_remote_sandbox("t1", user_id="u1") is None
    assert fake_cls.connect_calls == []


def test_create_metadata_records_the_snapshotted_skills_root(monkeypatch):
    provider = _make_provider(skills_container_path="/custom-skills")
    fake_cls = _install_fake_sdk(monkeypatch, provider)

    provider.acquire("t1", user_id="u1")

    assert fake_cls.create_calls[0]["metadata"]["deer_flow_skills_root"] == "/custom-skills"


def test_discover_remote_sandbox_walks_paginator(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = _FakePaginator(
        [
            [_info("sb-other", "u-x", "t-x")],
            [_info("sb-match", "u1", "t1")],
        ]
    )

    sid = p._discover_remote_sandbox("t1", user_id="u1")
    assert sid == "sb-match"
    assert p._thread_sandboxes[p._thread_key("t1", "u1")] == "sb-match"


def test_discover_remote_sandbox_accepts_legacy_list(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info("sb-legacy", "u1", "t1")]

    sid = p._discover_remote_sandbox("t1", user_id="u1")
    assert sid == "sb-legacy"


def test_discover_remote_sandbox_skips_dead_candidate(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info("sb-dead", "u1", "t1")]
    client = FakeClient(
        sandbox_id="sb-dead",
        commands=FakeCommandsAPI([FakeCommandsAPI.GONE]),
    )
    fake_cls.connect_factory = lambda _sid, **_kw: client

    assert p._discover_remote_sandbox("t1", user_id="u1") is None
    assert p._thread_key("t1", "u1") not in p._thread_sandboxes
    assert client.closed is True


def test_discover_remote_sandbox_tries_later_candidate_when_first_is_dead(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [
        _info("sb-a-dead", "u1", "t1"),
        _info("sb-b-live", "u1", "t1"),
    ]
    dead = FakeClient(
        sandbox_id="sb-a-dead",
        commands=FakeCommandsAPI([FakeCommandsAPI.GONE]),
    )
    live = FakeClient(sandbox_id="sb-b-live")
    fake_cls.connect_factory = lambda sid, **_kw: dead if sid == "sb-a-dead" else live

    assert p._discover_remote_sandbox("t1", user_id="u1") == "sb-b-live"
    assert dead.closed is True
    assert p._thread_sandboxes[p._thread_key("t1", "u1")] == "sb-b-live"
    assert "sb-b-live" in p._owned_sandbox_ids


def test_reconcile_defers_duplicate_with_live_peer_lease(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [
        _info("sb-canonical", "u1", "t1"),
        _info("sb-duplicate", "u1", "t1"),
    ]
    clients = {
        "sb-canonical": FakeClient(sandbox_id="sb-canonical"),
        "sb-duplicate": FakeClient(sandbox_id="sb-duplicate"),
    }
    fake_cls.connect_factory = lambda sid, **_kw: clients[sid]
    leases = {"sb-duplicate": ("owner-peer", "own")}
    p._ownership = FakeOwnershipStore(leases, owner_id=p._owner_id)
    p._config["reconciliation_grace_seconds"] = 0.0

    stats = p._reconcile_remote_sandboxes(now=time.monotonic())

    assert stats.adopted == 1
    assert stats.deferred == 1
    assert stats.killed == 0
    assert clients["sb-duplicate"].killed is False


def test_reconcile_kills_unowned_duplicate_after_grace(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [
        _info("sb-canonical", "u1", "t1"),
        _info("sb-duplicate", "u1", "t1"),
    ]
    clients = {
        "sb-canonical": FakeClient(sandbox_id="sb-canonical"),
        "sb-duplicate": FakeClient(sandbox_id="sb-duplicate"),
    }
    fake_cls.connect_factory = lambda sid, **_kw: clients[sid]
    p._config["reconciliation_grace_seconds"] = 5.0

    first = p._reconcile_remote_sandboxes(now=100.0)
    second = p._reconcile_remote_sandboxes(now=106.0)

    assert first.deferred == 1
    assert first.killed == 0
    assert second.killed == 1
    assert clients["sb-duplicate"].killed is True


def test_competing_reconcilers_only_one_kills_duplicate(monkeypatch):
    shared_leases: dict[str, tuple[str, str]] = {}
    shared_lock = threading.Lock()
    providers = [_make_provider(), _make_provider()]
    providers[0]._owner_id = "owner-a"
    providers[1]._owner_id = "owner-b"
    clients = {
        "sb-canonical": FakeClient(sandbox_id="sb-canonical"),
        "sb-duplicate": FakeClient(sandbox_id="sb-duplicate"),
    }
    kill_count = 0

    def kill_duplicate() -> None:
        nonlocal kill_count
        kill_count += 1
        clients["sb-duplicate"].killed = True
        clients["sb-duplicate"].commands._responses.append(FakeCommandsAPI.GONE)

    clients["sb-duplicate"].kill = kill_duplicate

    for provider in providers:
        fake_cls = _install_fake_sdk(monkeypatch, provider)
        fake_cls.list_return = [
            _info("sb-canonical", "u1", "t1"),
            _info("sb-duplicate", "u1", "t1"),
        ]
        fake_cls.connect_factory = lambda sid, **_kw: clients[sid]
        provider._ownership = FakeOwnershipStore(
            shared_leases,
            owner_id=provider._owner_id,
            lock=shared_lock,
        )
        provider._config["reconciliation_grace_seconds"] = 0.0

    results = [provider._reconcile_remote_sandboxes(now=100.0) for provider in providers]

    assert sum(result.killed for result in results) == 1
    assert kill_count == 1


def test_reconcile_honors_item_budget(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info(f"sb-{index}", "u1", f"t-{index}") for index in range(5)]
    p._config["reconciliation_max_items"] = 2

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert stats.discovered == 2
    assert len(fake_cls.connect_calls) == 2


def test_reconcile_honors_page_budget(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    paginator = _FakePaginator(
        [
            [_info("sb-first", "u1", "t1")],
            [_info("sb-never-read", "u2", "t2")],
        ]
    )
    fake_cls.list_return = paginator
    p._config["reconciliation_max_pages"] = 1

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert stats.discovered == 1
    assert stats.budget_exhausted is True
    assert paginator.calls == 1
    assert [call[0] for call in fake_cls.connect_calls] == ["sb-first"]


def test_reconcile_honors_wall_clock_budget(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info("sb-never-probed", "u1", "t1")]
    p._config["reconciliation_max_seconds"] = 0.5
    provider_mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    ticks = iter([0.0, 0.0, 0.0, 1.0, 1.0])
    monkeypatch.setattr(provider_mod.time, "monotonic", lambda: next(ticks))

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert stats.budget_exhausted is True
    assert fake_cls.connect_calls == []


def test_reconcile_adopts_canonical_after_restart_loses_local_state(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info("sb-existing", "u1", "t1")]

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert stats.adopted == 1
    assert p._thread_sandboxes[p._thread_key("t1", "u1")] == "sb-existing"
    assert "sb-existing" in p._owned_sandbox_ids


def test_reconcile_never_probes_or_adopts_a_warm_pool_sandbox(monkeypatch):
    # Regression for #5550: a warm-pool sandbox is locally tracked, so
    # reconciliation must not connect() to it (connect refreshes the remote
    # expiry and keeps the idle VM alive) nor adopt it back into _sandboxes.
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info("sb-warm", "u1", "t1")]
    p._warm_pool["sb-warm"] = (p._stable_seed("t1", "u1"), time.monotonic())

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert fake_cls.connect_calls == []
    assert stats.discovered == 1
    assert stats.adopted == 0
    assert "sb-warm" in p._warm_pool
    assert "sb-warm" not in p._sandboxes
    assert p._thread_sandboxes == {}


def test_reconcile_never_probes_a_locally_active_sandbox(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="sb-active")
    p._sandboxes["sb-active"] = _make_sandbox(client, sandbox_id="sb-active")
    p._thread_sandboxes[p._thread_key("t1", "u1")] = "sb-active"
    fake_cls.list_return = [_info("sb-active", "u1", "t1")]

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert fake_cls.connect_calls == []
    assert stats.adopted == 0
    assert p._sandboxes["sb-active"].client is client
    # The active VM's remote TTL is still refreshed through the cached client
    # so a turn longer than idle_timeout is not killed mid-execution.
    assert client.timeouts_set == [1800]


class _ReconciliationClock:
    """Control-plane model: connect only extends, set_timeout may shorten."""

    def __init__(self, expiry):
        self.now = 0.0
        self.expiry = float(expiry)
        self.events = []

    def set_timeout(self, seconds):
        self.expiry = self.now + seconds
        self.events.append([self.now, "set_timeout", seconds, self.expiry])

    def connect(self, sid, **kwargs):
        assert self.now < self.expiry, "cannot reconnect an expired running VM"
        timeout = kwargs.get("timeout") or 300
        self.expiry = max(self.expiry, self.now + timeout)
        self.events.append([self.now, "connect", timeout, self.expiry])
        return FakeClient(sandbox_id=sid)


def _bind_clock(monkeypatch, vm):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    # Patch this module's time binding, not the process-global time module.
    monkeypatch.setattr(mod, "time", SimpleNamespace(time=lambda: vm.now, monotonic=lambda: vm.now))


@pytest.mark.parametrize("idle_timeout, interval", [(0, 60), (30, 60), (600, 60), (1800, 60), (30, 300)])
def test_active_vm_survives_reconciliation_intervals(monkeypatch, idle_timeout, interval):
    provider = _make_provider(idle_timeout=idle_timeout)
    provider._config["reconciliation_interval_seconds"] = interval
    vm = _ReconciliationClock(idle_timeout or 300)
    _bind_clock(monkeypatch, vm)
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.list_return = [_info("sb-active", "u1", "t1")]
    sdk.connect_factory = vm.connect
    client = FakeClient(sandbox_id="sb-active")
    monkeypatch.setattr(client, "set_timeout", vm.set_timeout)
    provider._sandboxes["sb-active"] = _make_sandbox(client, sandbox_id="sb-active")
    provider._thread_sandboxes[provider._thread_key("t1", "u1")] = "sb-active"
    provider._publish_ownership("sb-active")

    # First pass at 10s, then the configured 60s maintenance cadence.
    # Reach beyond the initial 300s default without running a real clock.
    for tick in range(10, interval * 6 + 11, interval):
        vm.now = tick
        assert vm.now < vm.expiry, f"active VM expired at t={vm.expiry:g} before reconciliation t={tick} (idle_timeout={idle_timeout})"
        provider._reconcile_remote_sandboxes(now=vm.now)


def test_peer_owned_live_vm_keeps_shared_capacity_until_remote_disappearance(monkeypatch):
    old = _make_provider(replicas=1, idle_timeout=600, overflow_policy="reject")
    peer = _make_provider(replicas=1, idle_timeout=600, overflow_policy="reject")
    contender = _make_provider(replicas=1, idle_timeout=600, overflow_policy="reject")
    leases = {}
    for provider, owner in [(old, "owner-a"), (peer, "owner-b"), (contender, "owner-c")]:
        provider._owner_id = owner
        provider._ownership = FakeOwnershipStore(leases, owner_id=owner)
    store = _install_shared_deployment_capacity(old, peer, contender)
    # Stateful model of a one-slot shared ledger, using the production provider's
    # reserve path. Redis is replaced only at the store boundary.
    tracked = {"sb-peer"}
    reservations = set()
    released_while_live = []
    vm = _ReconciliationClock(600)
    _bind_clock(monkeypatch, vm)

    def release(sid):
        if sid == "sb-peer" and vm.now < vm.expiry:
            released_while_live.append({"id": sid, "owner": leases.get(sid), "time": vm.now, "expiry": vm.expiry})
        tracked.discard(sid)

    def reserve(token):
        if len(tracked) + len(reservations) >= 1:
            return ReserveStatus.FULL
        reservations.add(token)
        return ReserveStatus.GRANTED

    store.release.side_effect = release
    store.reserve.side_effect = reserve
    store.track.side_effect = lambda sid, **kw: tracked.add(sid)
    store.reconcile.side_effect = lambda **kw: tracked.update(kw["remote_sandboxes"]) or True
    old_sdk = _install_fake_sdk(monkeypatch, old)
    old_sdk.connect_factory = vm.connect
    entry = _info("sb-peer", "u1", "t1")
    entry.metadata["deer_flow_capacity_ledger"] = store.key

    client = FakeClient(sandbox_id="sb-peer")
    monkeypatch.setattr(client, "set_timeout", vm.set_timeout)
    old._sandboxes["sb-peer"] = _make_sandbox(client, sandbox_id="sb-peer")
    old._thread_sandboxes[old._thread_key("t1", "u1")] = "sb-peer"
    old._publish_ownership("sb-peer")
    monkeypatch.setattr(old, "_sync_outputs_to_host", lambda *args, **kwargs: None)
    old.release("sb-peer")
    assert "sb-peer" in old._warm_pool

    # Peer takeover and renewal shortly before the old parked deadline.
    vm.now = 590
    peer_client = FakeClient(sandbox_id="sb-peer")
    monkeypatch.setattr(peer_client, "set_timeout", vm.set_timeout)
    peer._publish_ownership("sb-peer")
    with peer._lock:
        peer._register_connected_sandbox("sb-peer", peer_client, thread_id="t1", user_id="u1")
    peer._refresh_remote_timeout(peer_client)
    assert leases["sb-peer"] == ("owner-b", "own")
    assert vm.expiry == 1190

    attempts = []

    def list_during_concurrent_reservation(_metadata):
        # Deterministic interleaving: reserve after local sweep and before remote
        # inventory reconciliation can restore a prematurely removed record.
        try:
            token = contender._reserve_capacity("t-new", "u-new")
        except SandboxCapacityExceededError:
            attempts.append("rejected")
        else:
            assert token in reservations
            attempts.append("granted")
        return [entry], False, True

    monkeypatch.setattr(old, "_list_remote_entries", list_during_concurrent_reservation)
    vm.now = 601
    old._reconcile_remote_sandboxes(now=vm.now)
    assert released_while_live == [], "old gateway released deployment capacity for a live peer-owned VM"
    assert attempts == ["rejected"], "a live VM plus another reservation exceeds the deployment limit of 1"


def test_reconcile_sweeps_expired_warm_pool_entry(monkeypatch):
    # Drop old local bookkeeping, but let the remote inventory (including its
    # missing-entry grace period) decide when shared capacity can be freed.
    p = _make_provider(idle_timeout=600)
    fake_cls = _install_fake_sdk(monkeypatch, p)
    store = _install_shared_deployment_capacity(p)
    fake_cls.list_return = []
    p._warm_pool["sb-old"] = (p._stable_seed("t1", "u1"), time.monotonic() - 601)
    p._owned_sandbox_ids.add("sb-old")
    p._mount_results["sb-old"] = MagicMock()
    p._ownership.take("sb-old")

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert "sb-old" not in p._warm_pool
    assert "sb-old" not in p._owned_sandbox_ids
    assert p._ownership.owner("sb-old") is None
    assert "sb-old" not in p._mount_results
    store.release.assert_not_called()
    assert store.reconcile.call_args.kwargs["complete"] is True
    assert store.reconcile.call_args.kwargs["remote_sandboxes"] == {}
    assert fake_cls.connect_calls == []
    assert stats.adopted == 0


def test_reconcile_keeps_unexpired_warm_pool_entry(monkeypatch):
    p = _make_provider(idle_timeout=600)
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = []
    p._warm_pool["sb-fresh"] = (p._stable_seed("t1", "u1"), time.monotonic())

    p._reconcile_remote_sandboxes(now=100.0)

    assert "sb-fresh" in p._warm_pool
    assert fake_cls.connect_calls == []


def test_reconcile_kills_remote_duplicate_of_a_warm_pool_sandbox(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [
        _info("sb-warm", "u1", "t1"),
        _info("sb-duplicate", "u1", "t1"),
    ]
    duplicate = FakeClient(sandbox_id="sb-duplicate")
    fake_cls.connect_factory = lambda sid, **_kw: duplicate if sid == "sb-duplicate" else FakeClient(sandbox_id=sid)
    p._warm_pool["sb-warm"] = (p._stable_seed("t1", "u1"), time.monotonic())
    p._config["reconciliation_grace_seconds"] = 0.0

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert [call[0] for call in fake_cls.connect_calls] == ["sb-duplicate"]
    assert duplicate.killed is True
    assert stats.killed == 1
    assert stats.duplicates == 1
    assert stats.adopted == 0
    assert "sb-warm" in p._warm_pool
    assert "sb-warm" not in p._sandboxes


def test_reconcile_adoption_recheck_treats_warm_pool_as_local(monkeypatch):
    # A sandbox released into the warm pool while reconciliation is mid-probe
    # must not be promoted back to active by the adoption path.
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info("sb-race", "u1", "t1")]
    client = FakeClient(sandbox_id="sb-race")

    def connect_and_park(sid, **_kw):
        p._warm_pool[sid] = (p._stable_seed("t1", "u1"), time.monotonic())
        return client

    fake_cls.connect_factory = connect_and_park

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert stats.adopted == 0
    assert "sb-race" in p._warm_pool
    assert "sb-race" not in p._sandboxes
    assert client.closed is True


def test_reconcile_bootstrap_failure_clears_inflight_after_peer_take(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    sandbox_id = "sb-racy-bootstrap"
    fake_cls.list_return = [_info(sandbox_id, "u1", "t1")]
    shared_leases: dict[str, tuple[str, str]] = {}
    shared_lock = threading.Lock()
    p._ownership = FakeOwnershipStore(
        shared_leases,
        owner_id=p._owner_id,
        lock=shared_lock,
    )
    peer_ownership = FakeOwnershipStore(
        shared_leases,
        owner_id="owner-peer",
        lock=shared_lock,
    )

    def peer_takes_before_bootstrap_fails(_command: str) -> SimpleNamespace:
        assert peer_ownership.take(sandbox_id) is True
        return SimpleNamespace(stdout="", stderr="permission denied", exit_code=1)

    client = FakeClient(
        sandbox_id=sandbox_id,
        commands=FakeCommandsAPI(
            [
                SimpleNamespace(stdout="ok", stderr="", exit_code=0),
                peer_takes_before_bootstrap_fails,
            ]
        ),
    )
    fake_cls.connect_factory = lambda _sid, **_kw: client

    stats = p._reconcile_remote_sandboxes(now=100.0)

    assert stats.adopted == 0
    assert stats.deferred == 1
    assert sandbox_id not in p._acquire_inflight
    assert sandbox_id not in p._unowned_remote_ops_in_progress
    assert p._reserved_slots == 0
    assert p._ownership.owner(sandbox_id) == "owner-peer"
    assert client.killed is False
    assert client.closed is True


def test_reconcile_kills_metadata_orphan_only_after_ttl(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [
        SimpleNamespace(
            sandbox_id="sb-orphan",
            metadata={"deer_flow_provider": "e2b_sandbox_provider"},
        )
    ]
    client = FakeClient(sandbox_id="sb-orphan")
    fake_cls.connect_factory = lambda _sid, **_kw: client
    p._config["reconciliation_orphan_ttl_seconds"] = 5.0

    first = p._reconcile_remote_sandboxes(now=100.0)
    second = p._reconcile_remote_sandboxes(now=106.0)

    assert first.deferred == 1
    assert first.killed == 0
    assert second.killed == 1
    assert client.killed is True


def test_reconcile_never_adopts_an_old_skills_root_and_reaps_it_after_grace(
    monkeypatch,
):
    provider = _make_provider(skills_container_path="/custom-skills")
    fake_cls = _install_fake_sdk(monkeypatch, provider)
    fake_cls.list_return = [
        _info(
            "sb-old-root",
            "u1",
            "t1",
            skills_container_path="/mnt/skills",
        )
    ]
    client = FakeClient(sandbox_id="sb-old-root")
    fake_cls.connect_factory = lambda _sid, **_kw: client
    provider._config["reconciliation_grace_seconds"] = 5.0

    first = provider._reconcile_remote_sandboxes(now=100.0)
    second = provider._reconcile_remote_sandboxes(now=106.0)

    assert first.adopted == 0
    assert first.deferred == 1
    assert provider._thread_key("t1", "u1") not in provider._thread_sandboxes
    assert second.killed == 1
    assert client.killed is True


def test_discover_remote_sandbox_discards_candidate_when_bootstrap_fails(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info("sb-broken", "u1", "t1")]
    client = FakeClient(
        sandbox_id="sb-broken",
        commands=FakeCommandsAPI(
            [
                SimpleNamespace(stdout="ok", stderr="", exit_code=0),
                SimpleNamespace(stdout="", stderr="permission denied", exit_code=1),
            ]
        ),
    )
    fake_cls.connect_factory = lambda _sid, **_kw: client

    assert p._discover_remote_sandbox("t1", user_id="u1") is None
    assert client.killed is True
    assert client.closed is True
    assert p._thread_key("t1", "u1") not in p._thread_sandboxes


def test_discovery_claims_ownership_before_bootstrap_cleanup(monkeypatch):
    events: list[str] = []

    class RecordingOwnershipStore(FakeOwnershipStore):
        def take(self, sandbox_id: str) -> bool:
            events.append("take")
            return super().take(sandbox_id)

        def claim(self, sandbox_id: str, *, for_destroy: bool = False) -> bool:
            events.append("claim-destroy" if for_destroy else "claim")
            return super().claim(sandbox_id, for_destroy=for_destroy)

        def release(self, sandbox_id: str) -> None:
            events.append("release")
            super().release(sandbox_id)

    p = _make_provider()
    p._ownership = RecordingOwnershipStore(
        {"sb-broken": ("owner-peer", "own")},
        owner_id=p._owner_id,
    )
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.list_return = [_info("sb-broken", "u1", "t1")]
    client = FakeClient(
        sandbox_id="sb-broken",
        commands=FakeCommandsAPI(
            [
                SimpleNamespace(stdout="ok", stderr="", exit_code=0),
                SimpleNamespace(stdout="", stderr="permission denied", exit_code=1),
            ]
        ),
    )
    client.kill = lambda: events.append("kill")
    fake_cls.connect_factory = lambda _sid, **_kw: client

    assert p._discover_remote_sandbox("t1", user_id="u1") is None
    assert events == ["take", "claim-destroy", "kill", "release"]


def test_bootstrap_failure_does_not_kill_without_destroy_lease(monkeypatch):
    p = _make_provider()
    client = FakeClient(
        sandbox_id="sb-peer",
        commands=FakeCommandsAPI([SimpleNamespace(stdout="", stderr="permission denied", exit_code=1)]),
    )
    p._ownership = FakeOwnershipStore(
        {"sb-peer": ("owner-peer", "own")},
        owner_id=p._owner_id,
    )

    error, remote_destroyed = p._bootstrap_or_discard(client, "sb-peer")

    assert error is not None
    assert remote_destroyed is False
    assert client.killed is False
    assert client.closed is True
    assert p._ownership.owner("sb-peer") == "owner-peer"


def test_kill_client_returns_exception_without_raising():
    p = _make_provider()
    store = _install_shared_deployment_capacity(p)
    failed_client = FakeClient()
    error = RuntimeError("already gone")
    failed_client.kill = MagicMock(side_effect=error)

    assert p._kill_client(failed_client) is error
    store.release.assert_not_called()

    client = FakeClient()
    assert p._kill_client(client) is None
    store.release.assert_called_once_with(client.sandbox_id)


def test_kill_client_reports_uncertain_cleanup_without_callable_kill():
    p = _make_provider()

    assert isinstance(p._kill_client(None), RuntimeError)
    assert isinstance(p._kill_client(SimpleNamespace()), RuntimeError)


def test_sandbox_config_validates_e2b_capacity_fields():
    config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        overflow_policy="burst",
        acquire_timeout=12,
        burst_limit=2,
    )

    assert config.overflow_policy == "burst"
    assert config.acquire_timeout == 12
    assert config.burst_limit == 2

    with pytest.raises(ValidationError):
        SandboxConfig(
            use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
            overflow_policy="invalid",
        )

    with pytest.raises(ValidationError):
        SandboxConfig(
            use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
            acquire_timeout=0,
        )

    with pytest.raises(ValidationError):
        SandboxConfig(
            use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
            burst_limit=-1,
        )

    with pytest.raises(ValidationError):
        SandboxConfig(
            use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
            replicas=0,
        )


def test_e2b_config_accepts_documented_reconciliation_fields(monkeypatch, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
        reconciliation_interval_seconds=60,
        reconciliation_grace_seconds=120,
        reconciliation_orphan_ttl_seconds=3600,
        reconciliation_max_pages=10,
        reconciliation_max_items=200,
        reconciliation_max_seconds=15,
    )
    provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(
            sandbox=config,
            skills=SimpleNamespace(container_path="/mnt/skills"),
        ),
    )

    with caplog.at_level("WARNING"):
        provider._load_config()

    assert "unknown sandbox config fields" not in caplog.text


def test_e2b_config_warns_about_unknown_fields(monkeypatch, caplog):
    from deerflow.sandbox.sandbox_provider import reset_sandbox_provider

    reset_sandbox_provider()
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
        overflo_policy="reject",
    )
    provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(
            sandbox=config,
            skills=SimpleNamespace(container_path="/mnt/skills"),
        ),
    )
    try:
        with caplog.at_level("WARNING"):
            provider._load_config()
        assert "overflo_policy" in caplog.text
    finally:
        reset_sandbox_provider()


def test_e2b_config_warns_about_unknown_fields_once_when_bound(monkeypatch, caplog):
    from deerflow.sandbox.sandbox_provider import bind_sandbox_config, reset_sandbox_provider

    reset_sandbox_provider()
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
        overflo_policy="reject",
    )
    provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(
            sandbox=config,
            skills=SimpleNamespace(container_path="/mnt/skills"),
        ),
    )
    try:
        with caplog.at_level("WARNING"):
            bind_sandbox_config(config)
        assert sum("overflo_policy" in record.getMessage() for record in caplog.records) == 1
        assert "E2BSandboxProvider: unknown sandbox config fields" not in caplog.text

        caplog.clear()
        with caplog.at_level("WARNING"):
            provider._load_config()
        assert "E2BSandboxProvider: unknown sandbox config fields" not in caplog.text
    finally:
        reset_sandbox_provider()


def test_e2b_bound_cold_start_suppresses_warning_for_construction_snapshot(monkeypatch, caplog):
    import deerflow.sandbox.sandbox_provider as sandbox_provider
    from deerflow.config.app_config import AppConfig
    from deerflow.config.app_config import get_app_config as load_app_config

    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
        overflo_policy="reject",
    )
    app_config = AppConfig(sandbox=config)
    monkeypatch.setattr(mod, "get_app_config", lambda: load_app_config())
    monkeypatch.setattr(sandbox_provider, "get_app_config", lambda: app_config)
    resolved: list[object] = []

    class _LoadConfigProvider:
        def __init__(self):
            resolved.append(mod.get_app_config().sandbox)
            provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
            provider._load_config()

        def reset(self):
            pass

    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *_args: _LoadConfigProvider)
    sandbox_provider.reset_sandbox_provider()
    try:
        with caplog.at_level("WARNING"):
            sandbox_provider.bind_sandbox_config(config)
        assert sum("overflo_policy" in record.getMessage() for record in caplog.records) == 1

        caplog.clear()
        with caplog.at_level("WARNING"):
            sandbox_provider.get_sandbox_provider()
        assert len(resolved) == 1
        assert resolved[0] is not config
        assert "E2BSandboxProvider: unknown sandbox config fields" not in caplog.text
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_e2b_pending_cold_start_marker_survives_unrelated_active_binding(monkeypatch, caplog):
    import deerflow.sandbox.sandbox_provider as sandbox_provider
    from deerflow.sandbox.sandbox_provider import bind_sandbox_config, reset_sandbox_provider

    reset_sandbox_provider()
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
        overflo_policy="reject",
    )
    provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(
            sandbox=config,
            skills=SimpleNamespace(container_path="/mnt/skills"),
        ),
    )
    try:
        bind_sandbox_config(SandboxConfig(use="local"))
        target_spec = sandbox_provider.resolve_and_validate_sandbox_config(config)
        validation_token = sandbox_provider._cold_start_validated_binding.set((target_spec, config))
        try:
            with caplog.at_level("WARNING"):
                provider._load_config()
            assert "E2BSandboxProvider: unknown sandbox config fields" not in caplog.text
        finally:
            sandbox_provider._cold_start_validated_binding.reset(validation_token)
    finally:
        reset_sandbox_provider()


def test_e2b_config_warns_for_different_same_provider_config_than_bound(monkeypatch, caplog):
    from deerflow.sandbox.sandbox_provider import bind_sandbox_config, reset_sandbox_provider

    reset_sandbox_provider()
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    validated_config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
    )
    typo_config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
        overflo_policy="reject",
    )
    provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(
            sandbox=typo_config,
            skills=SimpleNamespace(container_path="/mnt/skills"),
        ),
    )
    try:
        bind_sandbox_config(validated_config)
        caplog.clear()
        with caplog.at_level("WARNING"):
            provider._load_config()
        assert "E2BSandboxProvider: unknown sandbox config fields" in caplog.text
        assert "overflo_policy" in caplog.text
    finally:
        reset_sandbox_provider()


def test_e2b_config_warns_when_another_provider_is_bound(monkeypatch, caplog):
    from deerflow.sandbox.sandbox_provider import bind_sandbox_config, reset_sandbox_provider

    reset_sandbox_provider()
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
        overflo_policy="reject",
    )
    provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
    monkeypatch.setattr(
        mod,
        "get_app_config",
        lambda: SimpleNamespace(
            sandbox=config,
            skills=SimpleNamespace(container_path="/mnt/skills"),
        ),
    )
    try:
        bind_sandbox_config(SandboxConfig(use="local"))
        caplog.clear()
        with caplog.at_level("WARNING"):
            provider._load_config()
        assert "E2BSandboxProvider: unknown sandbox config fields" in caplog.text
        assert "overflo_policy" in caplog.text
    finally:
        reset_sandbox_provider()


def test_e2b_unbound_cold_start_warns_about_unknown_fields_once(monkeypatch, caplog):
    import deerflow.sandbox.sandbox_provider as sandbox_provider
    from deerflow.config.app_config import AppConfig
    from deerflow.config.app_config import get_app_config as load_app_config

    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
        overflo_policy="reject",
    )
    app_config = AppConfig(sandbox=config)
    monkeypatch.setattr(mod, "get_app_config", lambda: load_app_config())
    monkeypatch.setattr(sandbox_provider, "get_app_config", lambda: app_config)

    class _LoadConfigProvider:
        def __init__(self):
            provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
            provider._load_config()

        def reset(self):
            pass

    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *_args: _LoadConfigProvider)
    sandbox_provider.reset_sandbox_provider()
    try:
        with caplog.at_level("WARNING"):
            sandbox_provider.get_sandbox_provider()
        assert sum("overflo_policy" in record.getMessage() for record in caplog.records) == 1
        assert "E2BSandboxProvider: unknown sandbox config fields" not in caplog.text
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_e2b_unbound_cold_start_warns_when_config_hot_reloads_during_provider_construction(monkeypatch, caplog):
    import deerflow.sandbox.sandbox_provider as sandbox_provider

    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    validated_config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
    )
    hot_reloaded_config = SandboxConfig(
        use="deerflow.community.e2b_sandbox:E2BSandboxProvider",
        api_key="test-key",
        overflo_policy="reject",
    )
    current_app_config = {"value": SimpleNamespace(sandbox=validated_config, skills=SimpleNamespace(container_path="/mnt/skills"))}
    monkeypatch.setattr(mod, "get_app_config", lambda: current_app_config["value"])
    monkeypatch.setattr(sandbox_provider, "get_app_config", lambda: current_app_config["value"])

    class _LoadConfigProvider:
        def __init__(self):
            current_app_config["value"] = SimpleNamespace(sandbox=hot_reloaded_config, skills=SimpleNamespace(container_path="/mnt/skills"))
            provider = mod.E2BSandboxProvider.__new__(mod.E2BSandboxProvider)
            provider._load_config()

        def reset(self):
            pass

    monkeypatch.setattr(sandbox_provider, "resolve_class", lambda *_args: _LoadConfigProvider)
    sandbox_provider.reset_sandbox_provider()
    try:
        with caplog.at_level("WARNING"):
            sandbox_provider.get_sandbox_provider()
        assert "E2BSandboxProvider: unknown sandbox config fields" in caplog.text
        assert "overflo_policy" in caplog.text
    finally:
        sandbox_provider.reset_sandbox_provider()


def test_evict_oldest_warm_keeps_slot_when_kill_lookup_raises(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    error = RuntimeError("kill unavailable")

    class ClientWithBrokenKill:
        def __init__(self) -> None:
            self.closed = False

        @property
        def kill(self):
            raise error

        def close(self) -> None:
            self.closed = True

    client = ClientWithBrokenKill()
    fake_cls.connect_factory = lambda _sid, **_kw: client
    p._warm_pool["sb-warm"] = ("seed", 12345.0)

    assert p._evict_oldest_warm() is None
    assert client.closed is True
    assert p._eviction_tombstones == {"sb-warm"}
    assert p._transitioning_slots == 1
    assert "sb-warm" not in p._warm_pool
    assert "sb-warm" not in p._owned_sandbox_ids
    assert p._ownership.owner("sb-warm") is None


def test_evict_oldest_warm_defers_peer_owned_sandbox(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    p._warm_pool["sb-peer"] = ("seed", 12345.0)
    p._ownership = FakeOwnershipStore(
        {"sb-peer": ("owner-peer", "own")},
        owner_id=p._owner_id,
    )

    assert p._evict_oldest_warm() == "sb-peer"

    assert fake_cls.connect_calls == []
    assert "sb-peer" not in p._warm_pool
    assert p._eviction_tombstones == set()
    assert p._evictions_in_progress == set()
    assert p._transitioning_slots == 0
    assert p._ownership.owner("sb-peer") == "owner-peer"


def test_evict_oldest_warm_releases_destroy_lease_after_kill_failure(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="sb-warm")
    client.kill = MagicMock(side_effect=RuntimeError("transient kill failure"))
    fake_cls.connect_factory = lambda _sid, **_kw: client
    p._warm_pool["sb-warm"] = ("seed", 12345.0)
    p._owned_sandbox_ids.add("sb-warm")
    p._ownership.take("sb-warm")

    assert p._evict_oldest_warm() is None

    assert client.closed is True
    assert "sb-warm" not in p._warm_pool
    assert p._eviction_tombstones == {"sb-warm"}
    assert p._transitioning_slots == 1
    assert "sb-warm" not in p._owned_sandbox_ids
    assert p._ownership.owner("sb-warm") is None


def test_evict_oldest_warm_gives_another_warm_entry_a_turn_after_an_uncertain_kill(monkeypatch):
    """An unconfirmed eviction must not starve the rest of the warm pool.

    The uncertain VM stays charged as a tombstone, but the next attempt picks the
    other warm entry instead of retrying the same unkillable sandbox.
    """
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    survivor = FakeClient(sandbox_id="sb-survivor")

    def connect(sandbox_id, **_kw):
        if sandbox_id == "sb-uncertain":
            raise RuntimeError("unknown reconnect failure")
        return survivor

    fake_cls.connect_factory = connect
    p._warm_pool["sb-uncertain"] = ("seed", 1.0)
    p._warm_pool["sb-survivor"] = ("seed", 2.0)

    assert p._evict_oldest_warm() is None
    assert p._eviction_tombstones == {"sb-uncertain"}

    assert p._evict_oldest_warm() == "sb-survivor"
    assert p._eviction_tombstones == {"sb-uncertain"}
    assert "sb-survivor" not in p._warm_pool
    assert survivor.closed is True

    # This call prunes the id that has left the pool, then retries the tombstone.
    assert p._evict_oldest_warm() is None
    assert "sb-survivor" not in p._eviction_attempts


def test_evict_oldest_warm_queues_a_new_warm_entry_behind_a_pending_retry(monkeypatch):
    """A released replacement must not keep a tombstone from being retried.

    Under create/release churn every eviction is followed by a newly warmed
    entry.  If a fresh entry outranked the pending tombstone, the tombstone would
    never be examined again and its transitioning slot would stay charged.
    """
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    connect_calls: list[str] = []

    def connect(sandbox_id, **_kw):
        connect_calls.append(sandbox_id)
        if sandbox_id == "sb-uncertain":
            raise RuntimeError("unknown reconnect failure")
        return FakeClient(sandbox_id=sandbox_id)

    fake_cls.connect_factory = connect
    p._warm_pool["sb-uncertain"] = ("seed", 1.0)

    assert p._evict_oldest_warm() is None
    assert p._eviction_tombstones == {"sb-uncertain"}

    p._warm_pool["sb-replacement"] = ("seed", 2.0)
    connect_calls.clear()

    assert p._evict_oldest_warm() is None
    assert connect_calls == ["sb-uncertain"]
    assert "sb-replacement" in p._warm_pool


def test_evict_oldest_warm_uses_kill_helper_and_closes_client(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="sb-warm")
    fake_cls.connect_factory = lambda _sid, **_kw: client
    p._warm_pool["sb-warm"] = ("seed", 12345.0)
    kill_client = MagicMock(return_value=None)
    p._kill_client = kill_client

    assert p._evict_oldest_warm() == "sb-warm"
    kill_client.assert_called_once_with(client)
    assert client.closed is True


def test_discover_remote_sandbox_returns_none_when_list_raises(monkeypatch):
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)

    def boom(**kw):
        raise RuntimeError("API unreachable")

    fake_cls.list = boom
    assert p._discover_remote_sandbox("t1", user_id="u1") is None


def test_bootstrap_sandbox_paths_emits_expected_script():
    p = _make_provider()
    client = FakeClient()
    p._bootstrap_sandbox_paths(client)
    assert len(client.commands.calls) == 1
    script = client.commands.calls[0]
    assert "ln -sfn" in script
    assert "/mnt/user-data" in script
    assert "/mnt/acp-workspace" in script
    assert "BOOTSTRAP_OK" in script
    for sub in ("workspace", "uploads", "outputs", "acp-workspace"):
        assert f"/home/user/{sub}" in script


def test_bootstrap_sandbox_paths_raises_on_command_failure():
    p = _make_provider()

    def boom(_cmd: str) -> Any:
        raise RuntimeError("sudo not allowed")

    client = FakeClient(commands=FakeCommandsAPI([boom]))
    with pytest.raises(RuntimeError, match="bootstrap script raised"):
        p._bootstrap_sandbox_paths(client)


def test_acquire_cleans_up_and_fails_when_bootstrap_fails(monkeypatch):
    provider = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, provider)
    client = FakeClient(
        sandbox_id="bootstrap-failure",
        commands=FakeCommandsAPI([SimpleNamespace(stdout="", stderr="permission denied", exit_code=1)]),
    )
    fake_cls.create_factory = lambda **kwargs: client

    with pytest.raises(RuntimeError, match="bootstrap") as error:
        provider.acquire("thread-1", user_id="user-1")

    assert error.value.__cause__ is not None
    assert "permission denied" in str(error.value.__cause__)
    assert client.killed is True
    assert client.closed is True
    assert provider.get("bootstrap-failure") is None


def test_acquire_rejects_falsey_bootstrap_error(monkeypatch):
    class FalseyError(RuntimeError):
        def __bool__(self) -> bool:
            return False

    provider = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, provider)
    client = FakeClient(sandbox_id="bootstrap-failure")
    error = FalseyError("bootstrap failed")
    fake_cls.create_factory = lambda **kwargs: client
    provider._bootstrap_or_discard = MagicMock(return_value=(error, True))

    with pytest.raises(RuntimeError, match="bootstrap") as caught:
        provider.acquire("thread-1", user_id="user-1")

    assert caught.value.__cause__ is error
    assert provider.get("bootstrap-failure") is None


def test_acquire_closes_client_when_bootstrap_cleanup_kill_fails(monkeypatch):
    provider = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, provider)
    client = FakeClient(
        sandbox_id="bootstrap-failure",
        commands=FakeCommandsAPI([SimpleNamespace(stdout="", stderr="permission denied", exit_code=1)]),
    )
    client.kill = MagicMock(side_effect=RuntimeError("sandbox already gone"))
    fake_cls.create_factory = lambda **kwargs: client

    with pytest.raises(RuntimeError, match="bootstrap"):
        provider.acquire("thread-1", user_id="user-1")

    assert client.closed is True


def test_release_unknown_sandbox_id_is_noop():
    p = _make_provider()
    p.release("nonexistent")
    assert p._warm_pool == OrderedDict()


def test_release_dead_sandbox_skips_warm_pool(monkeypatch):
    p = _make_provider()
    client = FakeClient()
    sb = _make_sandbox(client, sandbox_id="sb-dead")
    sb._dead = True
    p._sandboxes["sb-dead"] = sb
    key = p._thread_key("t1", "u1")
    p._thread_sandboxes[key] = "sb-dead"

    p.release("sb-dead")

    assert "sb-dead" not in p._warm_pool, "dead sandbox must not be parked"
    assert "sb-dead" not in p._sandboxes
    assert key not in p._thread_sandboxes
    assert client.killed is True, "release of dead sandbox must kill the remote VM"


def test_release_healthy_sandbox_parks_in_warm_pool(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    cmds = FakeCommandsAPI([SimpleNamespace(stdout="", stderr="", exit_code=0)])
    client = FakeClient(commands=cmds)
    sb = _make_sandbox(client, sandbox_id="sb-warm-1")
    p._sandboxes["sb-warm-1"] = sb
    p._thread_sandboxes[p._thread_key("t1", "u1")] = "sb-warm-1"

    p.release("sb-warm-1")

    assert "sb-warm-1" in p._warm_pool
    seed_in_pool, _ts = p._warm_pool["sb-warm-1"]
    assert seed_in_pool == p._stable_seed("t1", "u1")
    assert client.killed is False
    assert client.timeouts_set


def test_acquire_waits_for_same_thread_release_transition(monkeypatch):
    provider = _make_provider()
    _install_fake_sdk(monkeypatch, provider)
    client = FakeClient(sandbox_id="sb-release-race")
    sandbox = _make_sandbox(client)
    provider._sandboxes[sandbox.id] = sandbox
    provider._thread_sandboxes[provider._thread_key("thread-1", "user-1")] = sandbox.id

    sync_started = threading.Event()
    allow_sync_to_finish = threading.Event()

    def blocking_sync(*_args, **_kwargs) -> None:
        sync_started.set()
        assert allow_sync_to_finish.wait(timeout=10)

    monkeypatch.setattr(provider, "_sync_outputs_to_host", blocking_sync)
    early_discovery = MagicMock(return_value="discovered-too-early")
    early_create = MagicMock(return_value="created-too-early")
    monkeypatch.setattr(provider, "_discover_remote_sandbox", early_discovery)
    monkeypatch.setattr(provider, "_create_sandbox", early_create)

    release_thread = threading.Thread(target=provider.release, args=(sandbox.id,))
    acquired: list[str] = []
    acquire_done = threading.Event()

    def acquire() -> None:
        acquired.append(provider.acquire("thread-1", user_id="user-1"))
        acquire_done.set()

    acquire_thread = threading.Thread(target=acquire)
    release_thread.start()
    assert sync_started.wait(timeout=10)
    acquire_thread.start()

    try:
        assert not acquire_done.wait(timeout=0.1), "acquire must wait while release is syncing outputs"
    finally:
        allow_sync_to_finish.set()
        release_thread.join(timeout=2)
        acquire_thread.join(timeout=2)

    assert not release_thread.is_alive()
    assert not acquire_thread.is_alive()
    assert acquired == [sandbox.id]
    early_discovery.assert_not_called()
    early_create.assert_not_called()


def test_release_skips_warm_pool_when_sync_reveals_dead_vm(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    client = FakeClient(commands=FakeCommandsAPI([FakeCommandsAPI.GONE]))
    sb = _make_sandbox(client, sandbox_id="sb-died-during-sync")
    p._sandboxes["sb-died-during-sync"] = sb
    p._thread_sandboxes[p._thread_key("t1", "u1")] = "sb-died-during-sync"

    p.release("sb-died-during-sync")

    assert sb.is_dead is True
    assert "sb-died-during-sync" not in p._warm_pool
    assert client.killed is True


@pytest.mark.anyio
async def test_shutdown_defers_teardown_and_fences_cached_acquire_while_maintenance_thread_is_alive():
    p = _make_provider()
    p._acquire_executor = ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix="e2b-shutdown-acquire-test",
    )
    client = FakeClient(sandbox_id="sb-owned")
    sandbox = _make_sandbox(client, sandbox_id="sb-owned")
    p._sandboxes = {"sb-owned": sandbox}
    p._owned_sandbox_ids = {"sb-owned"}
    p._thread_sandboxes[p._thread_key("thread-owned", "user-owned")] = "sb-owned"

    class JoinControlledThread:
        def __init__(self) -> None:
            self.alive = True
            self.join_timeout: float | None = None

        def join(self, timeout: float | None = None) -> None:
            self.join_timeout = timeout

        def is_alive(self) -> bool:
            return self.alive

    lease_thread = JoinControlledThread()
    p._lease_thread = lease_thread

    with pytest.raises(RuntimeError, match="lease renewal"):
        p.shutdown()

    assert p._shutdown_called is True
    assert p._shutdown_cleanup_pending is True
    assert p._maintenance_stop.is_set()
    assert p._sandboxes == {"sb-owned": sandbox}
    assert p._thread_sandboxes[p._thread_key("thread-owned", "user-owned")] == "sb-owned"
    assert client.killed is False
    assert lease_thread.join_timeout == 11.0

    with pytest.raises(SandboxCapacityExceededError) as sync_exc:
        p.acquire("thread-owned", user_id="user-owned")
    assert sync_exc.value.reason == "shutdown"

    with pytest.raises(SandboxCapacityExceededError) as async_exc:
        await p.acquire_async("thread-owned", user_id="user-owned")
    assert async_exc.value.reason == "shutdown"

    lease_thread.alive = False
    p.shutdown()

    assert p._shutdown_called is True
    assert p._shutdown_cleanup_pending is False
    assert p._sandboxes == {}
    assert client.killed is True


def test_atexit_shutdown_logs_pending_cleanup_without_raising(monkeypatch, caplog):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    p = _make_provider()

    def blocked_shutdown() -> None:
        with p._lock:
            p._shutdown_called = True
            p._shutdown_cleanup_pending = True
        raise mod._E2BMaintenanceShutdownTimeout("E2B maintenance thread shutdown timed out: lease renewal")

    monkeypatch.setattr(p, "shutdown", blocked_shutdown)

    p._shutdown_at_exit()

    assert p._shutdown_cleanup_pending is True
    assert "still pending at interpreter exit" in caplog.text


def test_signal_handler_forwards_original_action_when_shutdown_cleanup_is_pending(monkeypatch):
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    p = _make_provider()
    registered: dict[int, Any] = {}
    forwarded: list[tuple[int, Any]] = []

    def original_handler(signum, frame):
        forwarded.append((signum, frame))

    monkeypatch.setattr(signal, "getsignal", lambda _signum: original_handler)
    monkeypatch.setattr(signal, "signal", lambda signum, handler: registered.__setitem__(signum, handler))

    def blocked_shutdown() -> None:
        with p._lock:
            p._shutdown_called = True
            p._shutdown_cleanup_pending = True
        raise mod._E2BMaintenanceShutdownTimeout("E2B maintenance thread shutdown timed out: lease renewal")

    monkeypatch.setattr(p, "shutdown", blocked_shutdown)
    p._register_signal_handlers()

    frame = object()
    registered[signal.SIGTERM](signal.SIGTERM, frame)

    assert forwarded == [(signal.SIGTERM, frame)]
    assert p._shutdown_cleanup_pending is True


@pytest.mark.parametrize(
    ("host_owned", "expected"),
    [(False, {"SIGTERM", "SIGINT", "SIGHUP"}), (True, {"SIGHUP"})],
    ids=["standalone", "host-owned"],
)
def test_signal_handlers_leave_stop_signals_to_a_host_that_owns_shutdown(monkeypatch, host_owned, expected):
    """The Gateway drains runs before sandbox shutdown; only SIGHUP, which uvicorn ignores, keeps the fallback."""
    from deerflow.sandbox import sandbox_provider as registry

    if not hasattr(signal, "SIGHUP"):
        pytest.skip("SIGHUP not available on this platform")
    p = _make_provider()
    registered: dict[int, Any] = {}
    forwarded: list[tuple[int, Any]] = []
    shutdowns: list[None] = []

    def original_handler(signum, frame):
        forwarded.append((signum, frame))

    monkeypatch.setattr(signal, "getsignal", lambda _signum: original_handler)
    monkeypatch.setattr(signal, "signal", lambda signum, handler: registered.__setitem__(signum, handler))
    monkeypatch.setattr(p, "shutdown", lambda: shutdowns.append(None))

    if host_owned:
        with registry.hold_sandbox_shutdown_ownership():
            p._register_signal_handlers()
    else:
        p._register_signal_handlers()

    assert {signal.Signals(signum).name for signum in registered} == expected
    frame = object()
    registered[signal.SIGHUP](signal.SIGHUP, frame)
    assert shutdowns == [None]
    assert forwarded == [(signal.SIGHUP, frame)]


def test_shutdown_only_kills_sandboxes_owned_by_current_instance(monkeypatch):
    p = _make_provider()
    owned_client = FakeClient(sandbox_id="sb-owned")
    peer_client = FakeClient(sandbox_id="sb-peer")
    p._sandboxes = {
        "sb-owned": _make_sandbox(owned_client),
        "sb-peer": _make_sandbox(peer_client),
    }
    p._owned_sandbox_ids = {"sb-owned"}

    p.shutdown()

    assert owned_client.killed is True
    assert peer_client.killed is False
    assert peer_client.closed is True


def _setup_paths(monkeypatch, tmp_path):
    paths_mod = importlib.import_module("deerflow.config.paths")
    monkeypatch.setattr(paths_mod, "get_paths", lambda: Paths(base_dir=tmp_path), raising=False)


@pytest.mark.parametrize("home_dir", ["/home/user", "/home/custom"])
@pytest.mark.parametrize("async_acquire", [False, True])
def test_recreated_sandbox_restores_saved_thread_files(monkeypatch, tmp_path, home_dir, async_acquire):
    """A second turn must read saved bytes after the first VM expires."""
    _setup_paths(monkeypatch, tmp_path)
    provider = _make_provider()
    provider._config["home_dir"] = home_dir
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda *args: [])
    sdk = _install_fake_sdk(monkeypatch, provider)
    clients = []

    def create(**kwargs):
        client = FakeClient(sandbox_id=f"vm-{len(clients)}")
        clients.append(client)
        return client

    sdk.create_factory = create

    def acquire():
        if async_acquire:
            with ThreadPoolExecutor(max_workers=1) as executor:
                provider._acquire_executor = executor
                return asyncio.run(provider.acquire_async("t1", user_id="u1"))
        return provider.acquire("t1", user_id="u1")

    paths = Paths(base_dir=tmp_path)
    paths.ensure_thread_dirs("t1", user_id="u1")
    (paths.sandbox_uploads_dir("t1", user_id="u1") / "input.bin").write_bytes(b"\x00\xff")
    (paths.acp_workspace_dir("t1", user_id="u1") / "result.md").write_text("ACP result", encoding="utf-8")
    # Neither another owner nor another thread may supply the restored bytes.
    for user_id, thread_id in [("u2", "t1"), ("u1", "t2")]:
        paths.ensure_thread_dirs(thread_id, user_id=user_id)
        (paths.sandbox_outputs_dir(thread_id, user_id=user_id) / "private.txt").write_text("private", encoding="utf-8")

    first_id = acquire()
    first = provider.get(first_id)
    contents = {"outputs/test.md": "# Saved output\n", "workspace/nested/test.md": "# Saved work\n"}
    for relative, content in contents.items():
        first.write_file(f"/mnt/user-data/{relative}", content)
    listing = "".join(f"{len(content.encode())}\t2.000000000\t{home_dir}/{relative}\x00" for relative, content in contents.items())
    clients[0].commands._responses.append(SimpleNamespace(stdout=listing, stderr="", exit_code=0))
    provider.release(first_id)
    for relative, content in contents.items():
        assert (paths.thread_dir("t1", user_id="u1") / "user-data" / relative).read_text(encoding="utf-8") == content

    def expired(*args, **kwargs):
        raise RuntimeError(FakeCommandsAPI.NOT_FOUND_MSG)

    sdk.connect_factory = expired
    second_id = acquire()
    assert second_id != first_id
    second = provider.get(second_id)
    for relative, content in contents.items():
        assert second.read_file(f"/mnt/user-data/{relative}") == content
    assert clients[1].files.store[f"{home_dir}/uploads/input.bin"] == b"\x00\xff"
    assert clients[1].files.store[f"{home_dir}/acp-workspace/result.md"] == b"ACP result"
    assert not any("private.txt" in path for path in clients[1].files.store)
    assert second.mount_upload_result.completed_files == 4
    provider.shutdown()


@pytest.mark.parametrize("reuse", ["active", "warm", "discovered"])
def test_thread_restore_does_not_overwrite_live_sandbox(monkeypatch, tmp_path, reuse):
    _setup_paths(monkeypatch, tmp_path)
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda *args: [])
    sdk = _install_fake_sdk(monkeypatch, provider)
    paths = Paths(base_dir=tmp_path)
    paths.ensure_thread_dirs("t1", user_id="u1")
    (paths.sandbox_outputs_dir("t1", user_id="u1") / "test.md").write_text("stale", encoding="utf-8")
    client = FakeClient(files=FakeFilesAPI({"/home/user/outputs/test.md": b"newer"}))
    sdk.connect_factory = lambda *args, **kwargs: client
    if reuse == "active":
        provider._sandboxes[client.sandbox_id] = _make_sandbox(client, sandbox_id=client.sandbox_id)
        provider._thread_sandboxes[provider._thread_key("t1", "u1")] = client.sandbox_id
    elif reuse == "warm":
        provider._warm_pool[client.sandbox_id] = (provider._stable_seed("t1", "u1"), time.monotonic())
    else:
        sdk.list_return = [_info(client.sandbox_id, "u1", "t1")]
    sandbox_id = provider.acquire("t1", user_id="u1")
    assert provider.get(sandbox_id).read_file("/mnt/user-data/outputs/test.md") == "newer"
    assert client.files.write_calls == []
    provider.shutdown()


@pytest.mark.parametrize("failure", ["write", "file_limit", "byte_limit", "single_file_limit", "tree_file_limit", "tree_byte_limit", "deadline"])
def test_thread_restore_failure_discards_unusable_sandbox(monkeypatch, tmp_path, caplog, failure):
    _setup_paths(monkeypatch, tmp_path)
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda *args: [])
    sdk = _install_fake_sdk(monkeypatch, provider)
    client = FakeClient()
    sdk.create_factory = lambda **kwargs: client
    paths = Paths(base_dir=tmp_path)
    paths.ensure_thread_dirs("t1", user_id="u1")
    saved = paths.sandbox_outputs_dir("t1", user_id="u1") / "test.md"
    saved.write_bytes(b"saved")
    if failure == "write":
        monkeypatch.setattr(client.files, "write", MagicMock(side_effect=OSError("upload failed")))
    elif failure == "file_limit":
        monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_FILES", 0)
    elif failure == "byte_limit":
        monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_TOTAL_BYTES", 1)
    elif failure == "single_file_limit":
        monkeypatch.setattr(mod, "_MAX_MOUNT_FILE_SIZE", 1)
    elif failure == "tree_file_limit":
        monkeypatch.setattr(mod, "_MAX_MOUNT_FILES", 0)
    elif failure == "tree_byte_limit":
        monkeypatch.setattr(mod, "_MAX_MOUNT_TOTAL_SIZE", 1)
    else:
        provider._config["mount_upload_deadline_seconds"] = 0
    with pytest.raises(RuntimeError, match="restore.*thread") as error:
        provider.acquire("t1", user_id="u1")
    message = str(error.value)
    assert str(tmp_path) not in message
    assert "tree=" in message
    if failure.endswith("limit"):
        assert isinstance(error.value, mod._ThreadResourceRestoreLimitError)
        assert "tree=outputs" in message
        assert "Operator action required" in message
        assert "Retrying unchanged data" in message
        expected_limit = {
            "file_limit": "file count cap 0",
            "byte_limit": "total byte budget 1",
            "single_file_limit": "1-byte file limit",
            "tree_file_limit": "0-file limit",
            "tree_byte_limit": "1-byte total limit",
        }[failure]
        assert expected_limit in message
    else:
        assert not isinstance(error.value, mod._ThreadResourceRestoreLimitError)
        assert "Operator action required" not in message
        assert ("OSError" if failure == "write" else "time budget 0s") in message
    records = [r for r in caplog.records if "Failed to restore" in r.message]
    assert len(records) == 1
    assert records[0].exc_info is not None
    assert "u1" in records[0].message and "t1" in records[0].message
    if failure == "write":
        assert "upload failed" in caplog.text
    assert client.killed and client.closed
    assert not provider._sandboxes
    assert not provider._thread_sandboxes
    assert not provider._remote_ops_in_progress
    assert provider._reserved_slots == 0
    assert saved.read_bytes() == b"saved"
    provider.shutdown()


@pytest.mark.parametrize("cap", ["_MAX_MOUNT_PASS_FILES", "_MAX_MOUNT_PASS_TOTAL_BYTES"])
def test_thread_restore_shared_limit_requires_saved_data_remediation(monkeypatch, tmp_path, cap):
    _setup_paths(monkeypatch, tmp_path)
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, cap, 1)
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda *args: [])
    sdk = _install_fake_sdk(monkeypatch, provider)
    clients = []

    def create(**kwargs):
        client = FakeClient(sandbox_id=f"restore-{len(clients)}")
        clients.append(client)
        return client

    sdk.create_factory = create
    paths = Paths(base_dir=tmp_path)
    paths.ensure_thread_dirs("t1", user_id="u1")
    first = paths.sandbox_work_dir("t1", user_id="u1") / "first.txt"
    first.write_bytes(b"1")
    (paths.sandbox_outputs_dir("t1", user_id="u1") / "second.txt").write_bytes(b"2")
    try:
        for _ in range(2):
            with pytest.raises(mod._ThreadResourceRestoreLimitError, match="tree=outputs"):
                provider.acquire("t1", user_id="u1")
            assert clients[-1].killed and clients[-1].closed
            assert not provider._sandboxes
            assert provider._reserved_slots == 0
        # Only changing the persisted data resolves a deterministic budget breach.
        first.unlink()
        sandbox_id = provider.acquire("t1", user_id="u1")
        assert provider.get(sandbox_id) is not None
        assert clients[-1].files.write_calls == [("/home/user/outputs/second.txt", b"2")]
    finally:
        provider.shutdown()


def test_thread_restore_skips_links_and_unpublished_files(monkeypatch, tmp_path):
    from support.symlinks import symlink_or_skip

    _setup_paths(monkeypatch, tmp_path)
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda *args: [])
    paths = Paths(base_dir=tmp_path)
    paths.ensure_thread_dirs("t1", user_id="u1")
    uploads = paths.sandbox_uploads_dir("t1", user_id="u1")
    (uploads / "ready.txt").write_bytes(b"ready")
    (uploads / ".upload-inflight.part").write_bytes(b"partial")
    (uploads / "result.e2bsync.tmp").write_bytes(b"partial")
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    symlink_or_skip(uploads / "linked.txt", outside / "secret.txt")
    symlink_or_skip(uploads / "linked-dir", outside, target_is_directory=True)
    client = FakeClient()

    result = provider._apply_mounts(client, user_id="u1", thread_id="t1")

    assert client.files.write_calls == [("/home/user/uploads/ready.txt", b"ready")]
    assert result.completed_files == 1


@pytest.mark.parametrize("root", ["user", "thread", "workspace"])
def test_thread_restore_rejects_linked_resource_roots(monkeypatch, tmp_path, root):
    from support.symlinks import symlink_or_skip

    _setup_paths(monkeypatch, tmp_path)
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda *args: [])
    sdk = _install_fake_sdk(monkeypatch, provider)
    client = FakeClient()
    sdk.create_factory = lambda **kwargs: client
    paths = Paths(base_dir=tmp_path)
    roots = {
        "user": paths.user_dir("u1"),
        "thread": paths.thread_dir("t1", user_id="u1"),
        "workspace": paths.sandbox_work_dir("t1", user_id="u1"),
    }
    source = roots[root]
    source.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "private"
    outside.mkdir()
    symlink_or_skip(source, outside, target_is_directory=True)
    with pytest.raises(RuntimeError, match="restore.*thread"):
        provider.acquire("t1", user_id="u1")
    assert client.files.write_calls == []
    assert client.killed and client.closed
    provider.shutdown()


def test_thread_restore_shares_budget_with_optional_mounts(monkeypatch, tmp_path):
    _setup_paths(monkeypatch, tmp_path)
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")
    monkeypatch.setattr(mod, "_MAX_MOUNT_PASS_FILES", 1)
    provider = _make_provider()
    monkeypatch.setattr(provider, "_skill_projection_mounts", lambda *args: [])
    paths = Paths(base_dir=tmp_path)
    paths.ensure_thread_dirs("t1", user_id="u1")
    (paths.sandbox_outputs_dir("t1", user_id="u1") / "saved.txt").write_bytes(b"saved")
    optional = tmp_path / "optional.txt"
    optional.write_bytes(b"optional")
    provider._config["mounts"] = [SimpleNamespace(host_path=str(optional), container_path="/mnt/extra", read_only=False)]
    client = FakeClient()

    result = provider._apply_mounts(client, user_id="u1", thread_id="t1")

    assert client.files.write_calls == [("/home/user/outputs/saved.txt", b"saved")]
    assert result.truncated
    assert result.completed_files == 1


@pytest.mark.parametrize(
    "tree,path_method",
    [
        ("workspace", "sandbox_work_dir"),
        ("uploads", "sandbox_uploads_dir"),
        ("outputs", "sandbox_outputs_dir"),
        ("acp-workspace", "acp_workspace_dir"),
    ],
)
def test_thread_restore_scan_error_is_not_an_empty_directory(monkeypatch, tmp_path, caplog, tree, path_method):
    _setup_paths(monkeypatch, tmp_path)
    provider = _make_provider()
    paths = Paths(base_dir=tmp_path)
    paths.ensure_thread_dirs("t1", user_id="u1")

    unreadable_root = getattr(paths, path_method)("t1", user_id="u1")
    unreadable_root.mkdir(parents=True, exist_ok=True)
    original_walk = os.walk

    def unreadable(source, *, followlinks, onerror):
        if source == unreadable_root:
            onerror(PermissionError(13, "unreadable directory", str(source)))
        return original_walk(source, followlinks=followlinks, onerror=onerror)

    monkeypatch.setattr(os, "walk", unreadable)
    with pytest.raises(RuntimeError, match=f"tree={tree}.*PermissionError") as error:
        provider._apply_mounts(FakeClient(), user_id="u1", thread_id="t1")
    assert isinstance(error.value.__cause__, PermissionError)
    assert str(tmp_path) not in str(error.value)
    assert "unreadable directory" in caplog.text


def test_sync_outputs_to_host_writes_new_files(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    listing = "13\t2.000000000\t/home/user/outputs/random.pdf\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/random.pdf": b"%PDF-1.4hello"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-1")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    expected = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1") / "user-data" / "outputs" / "random.pdf"
    assert expected.exists()
    assert expected.read_bytes() == b"%PDF-1.4hello"


def test_sync_outputs_to_host_updates_changed_same_size_file(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    out_dir = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1") / "user-data" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "random.pdf"
    target.write_bytes(b"%PDF-1.4hello")
    os.utime(target, ns=(1_000_000_000, 1_000_000_000))

    listing = "13\t2.000000000\t/home/user/outputs/random.pdf\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/random.pdf": b"changed-value"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-2")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    assert files.read_calls, "same-size files must be checked for updates"
    assert target.read_bytes() == b"changed-value"
    assert target.stat().st_mtime_ns == 2_000_000_000


def test_sync_outputs_to_host_skips_file_when_manifest_matches(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    out_dir = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1") / "user-data" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "random.pdf"
    target.write_bytes(b"%PDF-1.4hello")
    os.utime(target, ns=(2_000_000_000, 2_000_000_000))

    listing = "13\t2.000000000\t/home/user/outputs/random.pdf\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/random.pdf": b"%PDF-1.4hello"})
    cmds = FakeCommandsAPI(
        [
            SimpleNamespace(stdout=listing, stderr="", exit_code=0),
            SimpleNamespace(stdout=listing, stderr="", exit_code=0),
        ]
    )
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-unchanged")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")
    files.read_calls.clear()
    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    assert files.read_calls == []
    assert target.read_bytes() == b"%PDF-1.4hello"


def test_sync_outputs_to_host_uses_manifest_when_host_mtime_is_rounded(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    paths = Paths(base_dir=tmp_path)
    thread_dir = paths.thread_dir("t1", user_id="u1")
    target = thread_dir / "user-data" / "outputs" / "random.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"%PDF-1.4hello")
    rounded_host_mtime_ns = 1_720_000_000_123_456_800
    os.utime(target, ns=(rounded_host_mtime_ns, rounded_host_mtime_ns))
    (thread_dir / ".e2b-output-sync.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sandbox_id": "sb-sync-manifest",
                "files": {
                    "outputs/random.pdf": {
                        "remote_size": 13,
                        "remote_mtime_ns": 1_720_000_000_123_456_789,
                        "host_size": 13,
                        "host_mtime_ns": rounded_host_mtime_ns,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    listing = "13\t1720000000.1234567890\t/home/user/outputs/random.pdf\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/random.pdf": b"%PDF-1.4hello"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(sandbox_id="sb-sync-manifest", commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-manifest")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    assert files.read_calls == []


def test_sync_outputs_to_host_records_variable_precision_remote_mtime(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    listing = "13\t1720000000.1234567890\t/home/user/outputs/random.pdf\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/random.pdf": b"%PDF-1.4hello"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-precision")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    manifest_path = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1") / ".e2b-output-sync.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["files"]["outputs/random.pdf"]["remote_mtime_ns"] == 1_720_000_000_123_456_789


def test_sync_outputs_to_host_removes_manifest_entries_for_deleted_files(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    paths = Paths(base_dir=tmp_path)
    thread_dir = paths.thread_dir("t1", user_id="u1")
    thread_dir.mkdir(parents=True, exist_ok=True)
    (thread_dir / ".e2b-output-sync.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sandbox_id": "sb-sync-cleanup",
                "files": {
                    "outputs/deleted.txt": {
                        "remote_size": 3,
                        "remote_mtime_ns": 1,
                        "host_size": 3,
                        "host_mtime_ns": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    listing = "5\t1720000000.1234567890\t/home/user/outputs/live.txt\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/live.txt": b"alive"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-cleanup")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    manifest = json.loads((thread_dir / ".e2b-output-sync.json").read_text(encoding="utf-8"))
    assert set(manifest["files"]) == {"outputs/live.txt"}


def test_sync_outputs_to_host_preserves_trailing_space_in_filename(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    # "report " (trailing space) is a legal Linux filename; the NUL-delimited
    # listing preserves it, but a .strip() on each entry would truncate it.
    listing = "5\t2.000000000\t/home/user/outputs/report \x00"
    files = FakeFilesAPI(store={"/home/user/outputs/report ": b"hello"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-space")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    expected = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1") / "user-data" / "outputs" / "report "
    assert expected.exists()
    assert expected.read_bytes() == b"hello"


def test_sync_outputs_to_host_skips_mtime_restoration_on_overflow(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    # os.utime raises OverflowError (not OSError) when the ns value is out of
    # range; the exact threshold is platform-dependent (macOS clamps, Linux
    # raises), so force the failure deterministically and assert the file is
    # still written and the manifest still updated.
    listing = "5\t1720000000.1234567890\t/home/user/outputs/far-future.txt\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/far-future.txt": b"hello"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-overflow")

    e2b_provider_mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")

    def _raise_overflow(path, times=None, ns=None):
        raise OverflowError("timestamp out of range")

    monkeypatch.setattr(e2b_provider_mod.os, "utime", _raise_overflow)

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    paths = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1")
    target = paths / "user-data" / "outputs" / "far-future.txt"
    assert target.exists()
    assert target.read_bytes() == b"hello"
    manifest = json.loads((paths / ".e2b-output-sync.json").read_text(encoding="utf-8"))
    assert manifest["files"]["outputs/far-future.txt"]["remote_size"] == 5


def test_sync_outputs_to_host_discards_manifest_from_another_sandbox(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    paths = Paths(base_dir=tmp_path)
    thread_dir = paths.thread_dir("t1", user_id="u1")
    target = thread_dir / "user-data" / "outputs" / "random.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"%PDF-1.4hello")
    remote_mtime_ns = 1_720_000_000_123_456_789
    os.utime(target, ns=(remote_mtime_ns, remote_mtime_ns))
    (thread_dir / ".e2b-output-sync.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sandbox_id": "sb-old",
                "files": {
                    "outputs/random.pdf": {
                        "remote_size": 13,
                        "remote_mtime_ns": remote_mtime_ns,
                        "host_size": 13,
                        "host_mtime_ns": remote_mtime_ns,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    listing = "13\t1720000000.1234567890\t/home/user/outputs/random.pdf\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/random.pdf": b"%PDF-1.4hello"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(sandbox_id="sb-new", commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-new")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    assert files.read_calls
    manifest = json.loads((thread_dir / ".e2b-output-sync.json").read_text(encoding="utf-8"))
    assert manifest["sandbox_id"] == "sb-new"


def test_sync_outputs_to_host_resets_empty_manifest_for_new_sandbox(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    thread_dir = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1")
    thread_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = thread_dir / ".e2b-output-sync.json"
    manifest_path.write_text(
        json.dumps(
            {
                "version": 1,
                "sandbox_id": "sb-old",
                "files": {
                    "outputs/stale.txt": {
                        "remote_size": 1,
                        "remote_mtime_ns": 1,
                        "host_size": 1,
                        "host_mtime_ns": 1,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    client = FakeClient(
        sandbox_id="sb-new",
        commands=FakeCommandsAPI([SimpleNamespace(stdout="", stderr="", exit_code=0)]),
    )
    sb = _make_sandbox(client, sandbox_id="sb-new")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest == {"version": 1, "sandbox_id": "sb-new", "files": {}}


def test_sync_outputs_to_host_restores_externally_modified_file(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    listing = "13\t1720000000.1234567890\t/home/user/outputs/random.pdf\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/random.pdf": b"%PDF-1.4hello"})
    cmds = FakeCommandsAPI(
        [
            SimpleNamespace(stdout=listing, stderr="", exit_code=0),
            SimpleNamespace(stdout=listing, stderr="", exit_code=0),
        ]
    )
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-local-change")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")
    target = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1") / "user-data" / "outputs" / "random.pdf"
    target.write_bytes(b"changed-value")
    os.utime(target, ns=(1_720_000_001_000_000_000, 1_720_000_001_000_000_000))

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    assert len(files.read_calls) == 2
    assert target.read_bytes() == b"%PDF-1.4hello"


def test_sync_outputs_to_host_marks_dead_on_sandbox_gone(monkeypatch, tmp_path):
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)
    cmds = FakeCommandsAPI([FakeCommandsAPI.GONE])
    client = FakeClient(commands=cmds)
    sb = _make_sandbox(client, sandbox_id="sb-sync-dead")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    assert sb.is_dead is True


def test_sync_outputs_to_host_uses_virtual_path_for_download(monkeypatch, tmp_path):
    """`download_file` requires paths under ``/mnt/user-data``; the sync
    helper must translate the physical /home/user/... back to the virtual
    prefix before calling it."""
    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)

    listing = "5\t2.000000000\t/home/user/outputs/sub/x.txt\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/sub/x.txt": b"hello"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-3")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    read_paths = [r[0] for r in files.read_calls]
    assert "/home/user/outputs/sub/x.txt" in read_paths


def test_sync_outputs_to_host_is_noop_when_client_closed():
    p = _make_provider()
    sb = _make_sandbox(FakeClient(), sandbox_id="sb-x")
    sb.close()
    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")


def test_read_file_supports_bounded_ranges():
    files = FakeFilesAPI(
        store={"/home/user/workspace/range.txt": b"line 1\nline 2\nline 3\nline 4\nline 5"},
    )
    client = FakeClient(files=files)
    sb = _make_sandbox(client, sandbox_id="sb-read-range")

    assert sb.read_file("/mnt/user-data/workspace/range.txt") == "line 1\nline 2\nline 3\nline 4\nline 5"
    assert sb.read_file("/mnt/user-data/workspace/range.txt", start_line=2, end_line=4) == "line 2\nline 3\nline 4"
    assert sb.read_file("/mnt/user-data/workspace/range.txt", start_line=4) == "line 4\nline 5"
    assert sb.read_file("/mnt/user-data/workspace/range.txt", end_line=2) == "line 1\nline 2"
    # A start past EOF comes back empty rather than raising, and a negative
    # start reads from the first line instead of wrapping around.
    assert sb.read_file("/mnt/user-data/workspace/range.txt", start_line=99) == ""
    assert sb.read_file("/mnt/user-data/workspace/range.txt", start_line=-1) == "line 1\nline 2\nline 3\nline 4\nline 5"
    assert sb.read_file("/mnt/user-data/workspace/range.txt", end_line=-1) == ""

    resolved_path = "/home/user/workspace/range.txt"
    assert all(path == resolved_path for path, _fmt in files.read_calls), files.read_calls


def test_read_file_returns_error_for_missing_file():
    client = FakeClient(files=FakeFilesAPI())
    sb = _make_sandbox(client, sandbox_id="sb-read-missing")

    content = sb.read_file("/mnt/user-data/workspace/missing.txt")

    assert content.startswith("Error:")
    assert isinstance(content, ReadFailureText)


def _outputs_dir(tmp_path):
    return Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1") / "user-data" / "outputs"


def test_sync_outputs_to_host_stops_at_file_count_cap(monkeypatch, tmp_path):
    """A pass downloads at most ``_MAX_SYNC_FILES`` artefacts, deferring the rest."""
    p = _make_provider()
    p._MAX_SYNC_FILES = 2
    _setup_paths(monkeypatch, tmp_path)

    names = ["a.txt", "b.txt", "c.txt", "d.txt"]
    listing = "".join(f"5\t2.000000000\t/home/user/outputs/{n}\x00" for n in names)
    files = FakeFilesAPI(store={f"/home/user/outputs/{n}": b"hello" for n in names})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    sb = _make_sandbox(FakeClient(commands=cmds, files=files), sandbox_id="sb-cap-files")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    out_dir = _outputs_dir(tmp_path)
    written = sorted(f.name for f in out_dir.iterdir()) if out_dir.exists() else []
    assert written == ["a.txt", "b.txt"]
    assert len(files.read_calls) == 2


def test_sync_outputs_to_host_stops_at_total_byte_budget(monkeypatch, tmp_path):
    """A pass stops before the cumulative download exceeds ``_MAX_SYNC_TOTAL_BYTES``."""
    p = _make_provider()
    p._MAX_SYNC_TOTAL_BYTES = 25  # fits two 10-byte files, not a third
    _setup_paths(monkeypatch, tmp_path)

    names = ["a.txt", "b.txt", "c.txt"]
    listing = "".join(f"10\t2.000000000\t/home/user/outputs/{n}\x00" for n in names)
    files = FakeFilesAPI(store={f"/home/user/outputs/{n}": b"0123456789" for n in names})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    sb = _make_sandbox(FakeClient(commands=cmds, files=files), sandbox_id="sb-cap-bytes")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    out_dir = _outputs_dir(tmp_path)
    written = sorted(f.name for f in out_dir.iterdir()) if out_dir.exists() else []
    assert written == ["a.txt", "b.txt"]
    assert len(files.read_calls) == 2


def test_sync_outputs_to_host_stops_at_deadline(monkeypatch, tmp_path):
    """A zero wall-clock budget aborts the pass before any download."""
    p = _make_provider()
    p._SYNC_DEADLINE_SECONDS = 0  # monotonic() >= deadline on the first entry
    _setup_paths(monkeypatch, tmp_path)

    listing = "5\t2.000000000\t/home/user/outputs/a.txt\x00"
    files = FakeFilesAPI(store={"/home/user/outputs/a.txt": b"hello"})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    sb = _make_sandbox(FakeClient(commands=cmds, files=files), sandbox_id="sb-cap-deadline")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    out_dir = _outputs_dir(tmp_path)
    assert not out_dir.exists() or list(out_dir.iterdir()) == []
    assert files.read_calls == []


def test_sync_outputs_to_host_truncated_pass_preserves_stale_manifest(monkeypatch, tmp_path):
    """A capped pass must not prune manifest entries it never got to inspect."""
    p = _make_provider()
    p._MAX_SYNC_FILES = 1
    _setup_paths(monkeypatch, tmp_path)
    thread_dir = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1")
    thread_dir.mkdir(parents=True, exist_ok=True)
    # A prior-sync entry for a file absent from this listing. A complete pass
    # would prune it as deleted; a truncated pass must leave it for next time.
    (thread_dir / ".e2b-output-sync.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sandbox_id": "sb-trunc",
                "files": {"outputs/kept.txt": {"remote_size": 3, "remote_mtime_ns": 1, "host_size": 3, "host_mtime_ns": 1}},
            }
        ),
        encoding="utf-8",
    )
    names = ["a.txt", "b.txt", "c.txt"]
    listing = "".join(f"5\t2.000000000\t/home/user/outputs/{n}\x00" for n in names)
    files = FakeFilesAPI(store={f"/home/user/outputs/{n}": b"hello" for n in names})
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    sb = _make_sandbox(FakeClient(sandbox_id="sb-trunc", commands=cmds, files=files), sandbox_id="sb-trunc")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    manifest = json.loads((thread_dir / ".e2b-output-sync.json").read_text(encoding="utf-8"))
    assert "outputs/kept.txt" in manifest["files"]  # un-reached entry survives
    assert "outputs/a.txt" in manifest["files"]  # the one download is recorded
    assert len(files.read_calls) == 1


def test_sync_outputs_to_host_converges_across_passes(monkeypatch, tmp_path):
    """The deferred tail drains over successive passes without re-downloading
    already-synced files.

    The budget check sits *below* the manifest-skip path, so a file synced in
    an earlier pass is skipped before it can consume the cap on later passes.
    That is what lets ``c``/``d`` finish instead of ``a``/``b`` being re-fetched
    every release forever. A refactor that moved the budget check above the skip
    would still pass the single-pass truncation tests but fail this one.
    """
    p = _make_provider()
    p._MAX_SYNC_FILES = 2
    _setup_paths(monkeypatch, tmp_path)

    names = ["a.txt", "b.txt", "c.txt", "d.txt"]
    listing = "".join(f"5\t2.000000000\t/home/user/outputs/{n}\x00" for n in names)
    files = FakeFilesAPI(store={f"/home/user/outputs/{n}": b"hello" for n in names})
    # One listing per pass; both passes share the same host tree, manifest and
    # files API (so downloads accumulate and the manifest carries over).
    cmds = FakeCommandsAPI(
        [
            SimpleNamespace(stdout=listing, stderr="", exit_code=0),
            SimpleNamespace(stdout=listing, stderr="", exit_code=0),
        ]
    )
    sb = _make_sandbox(FakeClient(commands=cmds, files=files), sandbox_id="sb-converge")
    out_dir = _outputs_dir(tmp_path)

    # Pass 1: the file cap stops the pass after a, b.
    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")
    assert sorted(f.name for f in out_dir.iterdir()) == ["a.txt", "b.txt"]
    assert [r[0] for r in files.read_calls] == [
        "/home/user/outputs/a.txt",
        "/home/user/outputs/b.txt",
    ]

    # Pass 2: a, b are manifest hits skipped before the budget check, so the cap
    # is spent draining the deferred tail c, d rather than re-downloading a, b.
    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")
    assert sorted(f.name for f in out_dir.iterdir()) == ["a.txt", "b.txt", "c.txt", "d.txt"]
    assert [r[0] for r in files.read_calls] == [
        "/home/user/outputs/a.txt",
        "/home/user/outputs/b.txt",
        "/home/user/outputs/c.txt",
        "/home/user/outputs/d.txt",
    ]


def test_download_file_uses_streaming_read_and_returns_full_bytes():
    payload = b"A" * (128 * 1024)  # 128 KiB — well below the cap.
    files = FakeFilesAPI(store={"/home/user/outputs/small.bin": payload})
    client = FakeClient(files=files)
    sb = _make_sandbox(client, sandbox_id="sb-stream-1")

    data = sb.download_file("/mnt/user-data/outputs/small.bin")

    assert data == payload
    formats_used = [fmt for _p, fmt in files.read_calls]
    assert "stream" in formats_used, f"expected download_file to invoke read(format='stream'), got {formats_used!r}"
    assert files.streams, "download_file must actually consume a stream"
    assert files.streams[-1].closed, "stream must be closed after successful read"


def test_download_file_streaming_raises_efbig_before_full_buffering():
    import errno as _errno

    from deerflow.community.e2b_sandbox import e2b_sandbox as e2b_sb_mod

    cap = e2b_sb_mod._MAX_DOWNLOAD_SIZE

    class _OversizeStream:
        def __init__(self) -> None:
            self.bytes_yielded = 0
            self.closed = False
            self._chunk = b"X" * (1024 * 1024)  # 1 MiB per chunk

        def __iter__(self):
            return self

        def __next__(self) -> bytes:
            if self.closed:
                raise StopIteration
            # Yield up to ``cap + a bit`` — the caller must abort before
            # actually buffering all of that in memory.
            if self.bytes_yielded > cap + 4 * len(self._chunk):
                raise StopIteration
            self.bytes_yielded += len(self._chunk)
            return self._chunk

        def close(self) -> None:
            self.closed = True

    stream = _OversizeStream()

    class _StubFilesAPI:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None]] = []

        def read(self, path: str, *, format: str | None = None):
            self.calls.append((path, format))
            assert format == "stream", "provider must request a streamed download"
            return stream

    files = _StubFilesAPI()
    client = FakeClient(files=files)  # type: ignore[arg-type]
    sb = _make_sandbox(client, sandbox_id="sb-stream-oversize")

    try:
        sb.download_file("/mnt/user-data/outputs/huge.bin")
    except OSError as exc:
        assert exc.errno == _errno.EFBIG, f"expected EFBIG, got errno={exc.errno!r} ({exc})"
    else:  # pragma: no cover - defensive
        raise AssertionError("download_file must raise OSError(EFBIG) on oversize stream")

    assert stream.closed is True, "stream must be closed on abort so the pooled connection is released"
    assert stream.bytes_yielded <= cap + 2 * 1024 * 1024, f"aborted too late: yielded={stream.bytes_yielded} vs cap={cap}"


def test_download_file_falls_back_to_buffered_read_for_legacy_sdk():

    class _LegacyFilesAPI:
        def __init__(self, data: bytes) -> None:
            self._data = data
            self.calls: list[tuple[str, str | None]] = []

        def read(self, path: str, *, format: str | None = None):
            self.calls.append((path, format))
            if format == "stream":
                raise TypeError("format='stream' unsupported")
            if format == "bytes":
                return self._data
            return self._data.decode("utf-8", errors="replace")

    files = _LegacyFilesAPI(b"legacy-payload")
    client = FakeClient(files=files)  # type: ignore[arg-type]
    sb = _make_sandbox(client, sandbox_id="sb-legacy")

    data = sb.download_file("/mnt/user-data/outputs/legacy.bin")
    assert data == b"legacy-payload"
    formats_used = [fmt for _p, fmt in files.calls]
    assert formats_used == ["stream", "bytes"], f"expected stream then bytes fallback, got {formats_used!r}"


def test_sync_outputs_to_host_skips_oversize_files(monkeypatch, tmp_path):
    from deerflow.community.e2b_sandbox import e2b_sandbox as e2b_sb_mod

    p = _make_provider()
    _setup_paths(monkeypatch, tmp_path)

    oversize = e2b_sb_mod._MAX_DOWNLOAD_SIZE + 1
    listing = f"{oversize}\t2.000000000\t/home/user/outputs/huge.bin\x00"
    files = FakeFilesAPI()  # no store entry: any read attempt would raise
    cmds = FakeCommandsAPI([SimpleNamespace(stdout=listing, stderr="", exit_code=0)])
    client = FakeClient(commands=cmds, files=files)
    sb = _make_sandbox(client, sandbox_id="sb-sync-oversize")

    p._sync_outputs_to_host(sb, thread_id="t1", user_id="u1")

    assert files.read_calls == [], "oversize files must be skipped without invoking download_file"
    host_target = Paths(base_dir=tmp_path).thread_dir("t1", user_id="u1") / "user-data" / "outputs" / "huge.bin"
    assert not host_target.exists(), "no oversize artefact must be written to host"


# ──────────────────────────────────────────────────────────────────────────────
# grep() directory-scoped glob filtering
#
# Real GNU grep's ``--include=PATTERN`` matches by basename only, at any
# depth -- it cannot express the directory-scoping portion of a pattern like
# ``src/*.js``. These tests can't invoke a real grep binary (the command
# runs remotely inside the e2b VM via the mocked ``client.commands.run``), so
# they instead supply the raw stdout a real broadened ``--include=*.js``
# grep would actually return (matches from every directory, not just the
# intended one) and assert ``E2BSandbox.grep`` narrows it down to the
# caller's real directory scope via ``path_matches`` -- the same helper
# ``glob()`` already uses -- exactly as verified empirically against a real
# GNU grep binary during development of this fix. Results are reported under
# the virtual prefix, not the backing home dir, so callers can feed them
# straight back into the file APIs.
# ──────────────────────────────────────────────────────────────────────────────


def _search_stdout(raw: str, *, status: int = 0) -> str:
    """Stdout of ``remote_search_command``: the results, then the search's status marker."""
    return f"{raw}\n__DF_SEARCH_STATUS__:{status}\n"


def test_grep_scoped_glob_excludes_unrelated_directory_matches():
    """Regression: grep(glob="src/*.js") must not leak matches from sibling
    directories that merely share the file extension."""
    raw_stdout = "/home/user/workspace/other_dir/unrelated.js\x001:console.log('needle in other_dir');\n/home/user/workspace/src/app.js\x001:console.log('needle in src');\n"
    client = FakeClient(commands=FakeCommandsAPI([SimpleNamespace(stdout=_search_stdout(raw_stdout), stderr="", exit_code=0)]))
    sb = _make_sandbox(client)

    matches, truncated = sb.grep("/mnt/user-data/workspace", "needle", glob="src/*.js")

    paths = [m.path for m in matches]
    assert paths == ["/mnt/user-data/workspace/src/app.js"]
    assert "/mnt/user-data/workspace/other_dir/unrelated.js" not in paths
    assert truncated is False


def test_grep_plain_glob_matches_files_in_any_directory():
    """No regression: a plain non-scoped glob (no ``/`` in the pattern) must
    keep matching files at any depth, same as before the directory-scoping
    fix."""
    raw_stdout = "/home/user/workspace/other_dir/deep/mod.py\x001:needle in a deeply nested file\n/home/user/workspace/src/app.py\x001:needle in a python file too\n"
    client = FakeClient(commands=FakeCommandsAPI([SimpleNamespace(stdout=_search_stdout(raw_stdout), stderr="", exit_code=0)]))
    sb = _make_sandbox(client)

    matches, truncated = sb.grep("/mnt/user-data/workspace", "needle", glob="*.py")

    paths = {m.path for m in matches}
    assert paths == {
        "/mnt/user-data/workspace/other_dir/deep/mod.py",
        "/mnt/user-data/workspace/src/app.py",
    }
    assert truncated is False


def test_grep_scoped_glob_still_passes_coarse_include_flag():
    """The coarse ``--include=<basename>`` pre-filter is kept as a perf
    optimization (it narrows what grep has to search) even though it can't
    express directory scoping by itself -- the real scoping enforcement
    happens in the post-filter, not by dropping ``--include``."""
    client = FakeClient(commands=FakeCommandsAPI([SimpleNamespace(stdout=_search_stdout("", status=1), stderr="", exit_code=0)]))
    sb = _make_sandbox(client)

    sb.grep("/mnt/user-data/workspace", "needle", glob="src/*.js")

    assert any("--include=*.js" in cmd for cmd in client.commands.calls)


def test_grep_without_glob_is_unaffected():
    """No regression: omitting ``glob`` entirely must return every match
    with no path-based post-filtering."""
    raw_stdout = "/home/user/workspace/anywhere/file.txt\x003:needle here\n"
    client = FakeClient(commands=FakeCommandsAPI([SimpleNamespace(stdout=_search_stdout(raw_stdout), stderr="", exit_code=0)]))
    sb = _make_sandbox(client)

    matches, truncated = sb.grep("/mnt/user-data/workspace", "needle")

    assert [m.path for m in matches] == ["/mnt/user-data/workspace/anywhere/file.txt"]
    assert truncated is False


def test_grep_single_file_path_with_matching_glob():
    """A basename glob must also apply when the search root is one file."""
    raw_stdout = "/home/user/uploads/report.md\x002:needle here\n"
    client = FakeClient(commands=FakeCommandsAPI([SimpleNamespace(stdout=_search_stdout(raw_stdout), stderr="", exit_code=0)]))
    sb = _make_sandbox(client)

    matches, truncated = sb.grep("/mnt/user-data/uploads/report.md", "needle", glob="*.md")

    assert [m.path for m in matches] == ["/mnt/user-data/uploads/report.md"]
    assert truncated is False


# Capacity enforcement tests (#4339)


def test_capacity_startup_failure_closes_the_ownership_store(monkeypatch):
    from deerflow.community.e2b_sandbox import e2b_sandbox_provider as provider

    monkeypatch.setattr(provider.E2BSandboxProvider, "_load_config", lambda self: {"replicas": 1, "overflow_policy": "wait"})
    ownership = MagicMock()
    monkeypatch.setattr(provider, "make_sandbox_ownership_store", lambda *args, **kwargs: ownership)
    capacity = MagicMock(side_effect=CapacityBackendError("discovery failed"))
    monkeypatch.setattr(provider, "make_e2b_capacity_store", capacity)
    with pytest.raises(CapacityBackendError, match="discovery failed"):
        provider.E2BSandboxProvider()
    capacity.assert_called_once()
    ownership.close.assert_called_once()


def test_deployment_capacity_reserves_commits_and_rejects_globally(monkeypatch) -> None:
    gateway_a = _make_provider(replicas=1, overflow_policy="reject")
    gateway_b = _make_provider(replicas=1, overflow_policy="reject")
    store = _install_shared_deployment_capacity(
        gateway_a,
        gateway_b,
        reserve_results=[ReserveStatus.GRANTED, ReserveStatus.FULL],
    )
    sdk_a = _install_fake_sdk(monkeypatch, gateway_a)
    sdk_b = FakeSandboxClass()
    monkeypatch.setattr(gateway_b, "_get_sandbox_cls", lambda: sdk_b)

    sandbox_id = gateway_a.acquire("thread-a", user_id="user-a")
    with pytest.raises(SandboxCapacityExceededError):
        gateway_b.acquire("thread-b", user_id="user-b")

    metadata = sdk_a.create_calls[0]["metadata"]
    assert metadata["deer_flow_capacity_ledger"] == store.key
    assert metadata["deer_flow_capacity_reservation"]
    store.track.assert_called_once_with(
        sandbox_id,
        reservation_token=metadata["deer_flow_capacity_reservation"],
    )
    assert len(sdk_a.create_calls) == 1
    assert sdk_b.create_calls == []
    assert store.reserve.call_count == 2


def test_ambiguous_create_failure_retains_deployment_reservation(monkeypatch) -> None:
    provider = _make_provider(replicas=1, overflow_policy="reject")
    store = _install_shared_deployment_capacity(provider)
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.create_factory = lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("control-plane timeout"))

    with pytest.raises(RuntimeError, match="control-plane timeout"):
        provider.acquire("thread-a", user_id="user-a")

    assert provider._reserved_slots == 0
    store.reserve.assert_called_once()
    store.track.assert_not_called()
    store.release.assert_not_called()


def test_discovery_uses_sdk_query_and_tracks_without_reserving(monkeypatch) -> None:
    provider = _make_provider(replicas=1, overflow_policy="reject")
    store = _install_shared_deployment_capacity(provider)
    sdk = _install_fake_sdk(monkeypatch, provider)
    entry = SimpleNamespace(
        sandbox_id="sandbox-existing",
        metadata={
            "deer_flow_provider": "e2b_sandbox_provider",
            "deer_flow_user": "user-a",
            "deer_flow_thread": "thread-a",
            "deer_flow_skills_root": "/mnt/skills",
            "deer_flow_capacity_ledger": store.key,
        },
    )
    expected_query = {
        key: entry.metadata[key]
        for key in (
            "deer_flow_provider",
            "deer_flow_user",
            "deer_flow_thread",
            "deer_flow_skills_root",
        )
    }
    sdk.list_return = SimpleNamespace(
        has_next=False,
        next_items=lambda: [entry] if sdk.list_calls[-1]["query"].metadata == expected_query else [],
    )
    assert provider.acquire("thread-a", user_id="user-a") == entry.sandbox_id
    assert sdk.create_calls == []
    store.reserve.assert_not_called()
    store.track.assert_called_once_with(entry.sandbox_id, reservation_token=None)


def test_reconciliation_repairs_crash_and_uses_safe_reservation_age(monkeypatch) -> None:
    provider = _make_provider(replicas=1, overflow_policy="reject")
    provider._ownership_config.renewal_interval_seconds = 1.0
    provider._ownership_config.ttl_multiplier = 2.0
    provider._config["reconciliation_grace_seconds"] = 0.0
    store = _install_shared_deployment_capacity(provider)
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.list_return = [
        {
            "sandbox_id": "sandbox-existing",
            "metadata": {
                "deer_flow_provider": "e2b_sandbox_provider",
                "deer_flow_capacity_ledger": store.key,
                "deer_flow_capacity_reservation": "reservation-crashed",
            },
        },
        {
            "sandbox_id": "sandbox-other-deployment",
            "metadata": {
                "deer_flow_provider": "e2b_sandbox_provider",
                "deer_flow_capacity_ledger": "deerflow:other:e2b-capacity",
            },
        },
    ]

    stats = provider._reconcile_remote_sandboxes(now=100.0)
    args = store.reconcile.call_args.kwargs
    assert stats.discovered == 1
    assert args["remote_sandboxes"] == {"sandbox-existing": "reservation-crashed"}
    assert args["complete"] is True
    assert args["reservation_max_age_ms"] == 120_000


def test_failed_inventory_and_redis_error_both_prevent_create(monkeypatch) -> None:
    provider = _make_provider(replicas=1, overflow_policy="reject")
    store = _install_shared_deployment_capacity(
        provider,
        reserve_results=[ReserveStatus.NOT_READY],
    )
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.list = MagicMock(side_effect=RuntimeError("E2B unavailable"))

    provider._reconcile_remote_sandboxes(now=100.0)

    reconcile_args = store.reconcile.call_args.kwargs
    assert reconcile_args["complete"] is False
    assert reconcile_args["remote_sandboxes"] == {}
    with pytest.raises(SandboxCapacityExceededError):
        provider._create_sandbox("thread-a", user_id="user-a")
    store.reserve.side_effect = CapacityBackendError("Redis unavailable")
    with pytest.raises(SandboxCapacityExceededError) as error:
        provider._create_sandbox("thread-a", user_id="user-a")

    assert error.value.reason == "capacity_backend"
    assert sdk.create_calls == []
    assert provider._reserved_slots == 0


def test_capacity_reject_policy_raises_when_full(monkeypatch):
    """With overflow_policy='reject' and replicas=1, a second acquire raises
    SandboxCapacityExceededError instead of creating an unbounded sandbox."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    sid1 = p.acquire("t1", user_id="u1")
    assert sid1 is not None
    assert len(p._sandboxes) == 1

    with pytest.raises(SandboxCapacityExceededError) as exc_info:
        p.acquire("t2", user_id="u2")
    assert exc_info.value.replicas == 1
    assert exc_info.value.retry_after_seconds > 0
    assert exc_info.value.details["code"] == "SANDBOX_CAPACITY_EXCEEDED"
    assert exc_info.value.details["retryable"] is True
    assert len(fake_cls.create_calls) == 1  # no second create


def test_capacity_reject_frees_slot_on_release(monkeypatch):
    """Releasing a sandbox frees a capacity slot so the next acquire succeeds."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    _install_fake_sdk(monkeypatch, p)

    sid1 = p.acquire("t1", user_id="u1")
    p.release(sid1)

    sid2 = p.acquire("t2", user_id="u2")
    assert sid2 is not None
    assert sid2 != sid1


def test_capacity_reject_evicts_other_thread_warm_entry_before_create(monkeypatch):
    """Reject policy can evict one warm VM before it rejects new capacity."""
    p = _make_provider(replicas=3, overflow_policy="reject")
    store = _install_shared_deployment_capacity(
        p,
        reserve_results=[ReserveStatus.GRANTED, ReserveStatus.FULL, ReserveStatus.GRANTED],
    )
    fake_cls = _install_fake_sdk(monkeypatch, p)

    sid1 = p.acquire("t1", user_id="u1")
    p.release(sid1)
    assert len(p._warm_pool) == 1

    sid2 = p.acquire("t2", user_id="u2")

    assert sid2 != sid1
    assert len(p._warm_pool) == 0
    assert len(fake_cls.create_calls) == 2
    store.release.assert_called_once_with(sid1)


def test_capacity_wait_policy_times_out(monkeypatch):
    """With overflow_policy='wait' and a short timeout, the provider raises
    SandboxCapacityExceededError when no slot frees up."""
    p = _make_provider(replicas=1, overflow_policy="wait", acquire_timeout=1)
    _install_fake_sdk(monkeypatch, p)

    p.acquire("t1", user_id="u1")

    with pytest.raises(SandboxCapacityExceededError) as exc_info:
        p.acquire("t2", user_id="u2")
    assert "Timed out" in str(exc_info.value)


def test_capacity_wait_policy_succeeds_when_slot_freed(monkeypatch):
    """A blocked waiter proceeds once a slot is freed by another thread."""
    p = _make_provider(replicas=1, overflow_policy="wait", acquire_timeout=10)
    _install_fake_sdk(monkeypatch, p)

    sid1 = p.acquire("t1", user_id="u1")

    results: list[str | Exception] = []
    barrier = threading.Barrier(2, timeout=5)
    acquired = threading.Event()

    def waiter() -> None:
        barrier.wait()
        try:
            results.append(p.acquire("t2", user_id="u2"))
        except Exception as e:
            results.append(e)
        acquired.set()

    t = threading.Thread(target=waiter)
    t.start()
    barrier.wait()

    # Give the waiter a moment to block on the condition.
    time.sleep(0.2)

    p.release(sid1)
    t.join(timeout=5)

    assert not t.is_alive(), "waiter thread must complete"
    assert len(results) == 1
    assert isinstance(results[0], str)


def test_capacity_burst_policy_allows_limited_overflow(monkeypatch):
    """With overflow_policy='burst' and burst_limit=2, the provider allows
    up to replicas + burst_limit sandboxes."""
    p = _make_provider(replicas=1, overflow_policy="burst", burst_limit=2)
    _install_fake_sdk(monkeypatch, p)

    sids = []
    for i in range(3):  # replicas(1) + burst(2) = 3
        sids.append(p.acquire(f"t{i}", user_id=f"u{i}"))
    assert len(sids) == 3
    assert len(p._sandboxes) == 3

    with pytest.raises(SandboxCapacityExceededError):
        p.acquire("t-extra", user_id="u-extra")


@pytest.mark.parametrize("overflow_policy", ["reject", "wait"])
def test_non_burst_policy_ignores_burst_limit(monkeypatch, overflow_policy):
    """Only the burst policy can use slots above the replica limit."""
    p = _make_provider(
        replicas=1,
        overflow_policy=overflow_policy,
        acquire_timeout=1,
        burst_limit=2,
    )
    fake_cls = _install_fake_sdk(monkeypatch, p)

    p.acquire("t1", user_id="u1")

    with pytest.raises(SandboxCapacityExceededError):
        p.acquire("t2", user_id="u2")

    assert len(fake_cls.create_calls) == 1


def test_capacity_burst_with_zero_limit_falls_back_to_reject(monkeypatch):
    """overflow_policy='burst' with burst_limit=0 is treated as 'reject'."""
    p = _make_provider(replicas=1, overflow_policy="burst", burst_limit=0)
    _install_fake_sdk(monkeypatch, p)

    p.acquire("t1", user_id="u1")

    with pytest.raises(SandboxCapacityExceededError):
        p.acquire("t2", user_id="u2")


def test_capacity_release_on_create_failure(monkeypatch):
    """A failed create releases the reserved slot so capacity is not leaked."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    call_count = 0

    def flaky_create(**kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("API down")
        return FakeClient(sandbox_id=f"sb-{call_count}")

    fake_cls.create_factory = flaky_create

    with pytest.raises(RuntimeError, match="API down"):
        p.acquire("t1", user_id="u1")

    assert p._reserved_slots == 0
    sid = p.acquire("t1", user_id="u1")
    assert sid is not None


def test_capacity_release_on_bootstrap_failure(monkeypatch):
    """A failed bootstrap releases the reserved slot."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    call_count = 0

    def flaky_create(**kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return FakeClient(
                sandbox_id="sb-broken",
                commands=FakeCommandsAPI([SimpleNamespace(stdout="", stderr="fail", exit_code=1)]),
            )
        return FakeClient(sandbox_id=f"sb-ok-{call_count}")

    fake_cls.create_factory = flaky_create

    with pytest.raises(RuntimeError, match="bootstrap"):
        p.acquire("t1", user_id="u1")

    assert p._reserved_slots == 0
    sid = p.acquire("t1", user_id="u1")
    assert sid is not None


def test_capacity_reject_policy_does_not_leak_reserved_slots(monkeypatch):
    """Repeated reject failures must not accumulate reserved slots."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    _install_fake_sdk(monkeypatch, p)

    p.acquire("t1", user_id="u1")

    for _ in range(5):
        with pytest.raises(SandboxCapacityExceededError):
            p.acquire("t-extra", user_id="u-extra")
        assert p._reserved_slots == 0


def test_capacity_keeps_slot_when_warm_eviction_reconnect_fails(monkeypatch):
    """An uncertain warm eviction must not make room for a new VM."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    fake_cls.connect_factory = lambda _sid, **_kw: (_ for _ in ()).throw(RuntimeError("gone"))

    sid1 = p.acquire("t1", user_id="u1")
    p.release(sid1)
    assert len(p._warm_pool) == 1
    assert len(p._sandboxes) == 0

    with pytest.raises(SandboxCapacityExceededError):
        p.acquire("t2", user_id="u2")

    assert len(fake_cls.create_calls) == 1
    assert "sb-1" not in p._warm_pool
    assert p._transitioning_slots == 1


def test_capacity_keeps_slot_when_warm_reclaim_reconnect_fails(monkeypatch):
    """An uncertain warm reclaim must not make room for a new VM."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    sid = p.acquire("t1", user_id="u1")
    p.release(sid)
    fake_cls.connect_factory = lambda _sid, **_kw: (_ for _ in ()).throw(RuntimeError("network down"))

    with pytest.raises(SandboxCapacityExceededError):
        p.acquire("t1", user_id="u1")

    assert len(fake_cls.create_calls) == 1
    assert p._eviction_tombstones == {sid}
    assert p._reserved_slots == 0
    assert p._transitioning_slots == 1

    destroy_client = FakeClient(sandbox_id=sid)
    fake_cls.connect_factory = lambda _sid, **_kw: destroy_client
    assert p.acquire("t2", user_id="u2") != sid
    assert destroy_client.killed
    assert p._transitioning_slots == 0


def test_shutdown_during_reclaim_reconnect_failure_tracks_vm(monkeypatch):
    """Shutdown must see a warm VM while reclaim reconnects."""
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    sid = p.acquire("t1", user_id="u1")
    p.release(sid)

    reconnect_started = threading.Event()
    allow_failure = threading.Event()
    shutdown_client = FakeClient(sandbox_id=sid)
    calls = 0

    def reconnect(_sid, **_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            reconnect_started.set()
            assert allow_failure.wait(timeout=10)
            raise RuntimeError("network down")
        return shutdown_client

    fake_cls.connect_factory = reconnect
    result: list[str | None] = []
    reclaim = threading.Thread(
        target=lambda: result.append(p._reclaim_warm_pool_sandbox("t1", user_id="u1")),
    )
    reclaim.start()
    assert reconnect_started.wait(timeout=10)

    p.shutdown()
    allow_failure.set()
    reclaim.join(timeout=5)

    assert result == [None]
    assert shutdown_client.killed
    assert p._warm_pool == {}
    assert p._eviction_tombstones == set()
    assert p._remote_ops_in_progress == set()


def test_capacity_keeps_slot_when_warm_reclaim_bootstrap_kill_fails(monkeypatch):
    """An uncertain reclaim cleanup must not make room for a new VM."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    sid = p.acquire("t1", user_id="u1")
    p.release(sid)
    reconnect_client = FakeClient(
        sandbox_id=sid,
        commands=FakeCommandsAPI(
            [
                SimpleNamespace(stdout="ok", stderr="", exit_code=0),
                SimpleNamespace(stdout="", stderr="bootstrap failed", exit_code=1),
            ]
        ),
    )
    reconnect_client.kill = MagicMock(side_effect=RuntimeError("kill failed"))
    fake_cls.connect_factory = lambda _sid, **_kw: reconnect_client

    with pytest.raises(SandboxCapacityExceededError):
        p.acquire("t1", user_id="u1")

    assert len(fake_cls.create_calls) == 1
    assert p._eviction_tombstones == {sid}
    assert p._reserved_slots == 0
    assert p._transitioning_slots == 1


def test_capacity_keeps_slot_when_create_bootstrap_kill_fails(monkeypatch):
    """An uncertain create cleanup must not make room for a new VM."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(
        sandbox_id="bootstrap-uncertain",
        commands=FakeCommandsAPI([SimpleNamespace(stdout="", stderr="bootstrap failed", exit_code=1)]),
    )
    client.kill = MagicMock(side_effect=RuntimeError("kill failed"))
    fake_cls.create_factory = lambda **_kw: client

    with pytest.raises(RuntimeError, match="bootstrap"):
        p.acquire("t1", user_id="u1")

    fake_cls.connect_factory = lambda _sid, **_kw: (_ for _ in ()).throw(RuntimeError("network down"))
    with pytest.raises(SandboxCapacityExceededError):
        p.acquire("t2", user_id="u2")

    assert len(fake_cls.create_calls) == 1
    assert p._eviction_tombstones == {client.sandbox_id}
    assert p._reserved_slots == 0
    assert p._transitioning_slots == 1

    destroy_client = FakeClient(sandbox_id=client.sandbox_id)
    fake_cls.connect_factory = lambda _sid, **_kw: destroy_client
    fake_cls.create_factory = lambda **_kw: FakeClient(sandbox_id="bootstrap-replacement")
    assert p.acquire("t2", user_id="u2") != client.sandbox_id
    assert destroy_client.killed
    assert p._transitioning_slots == 0


def test_shutdown_during_create_bootstrap_kill_failure_tracks_vm(monkeypatch):
    """Shutdown must see a created VM while bootstrap is in progress."""
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="create-bootstrap-race")
    client.kill = MagicMock(side_effect=RuntimeError("kill failed"))
    fake_cls.create_factory = lambda **_kw: client
    shutdown_client = FakeClient(sandbox_id=client.sandbox_id)
    fake_cls.connect_factory = lambda _sid, **_kw: shutdown_client
    bootstrap_started = threading.Event()
    allow_failure = threading.Event()

    def slow_bootstrap(_client):
        bootstrap_started.set()
        assert allow_failure.wait(timeout=10)
        raise RuntimeError("bootstrap failed")

    monkeypatch.setattr(p, "_bootstrap_sandbox_paths", slow_bootstrap)
    result: list[Exception] = []

    def create():
        try:
            p.acquire("t1", user_id="u1")
        except Exception as error:
            result.append(error)

    create_thread = threading.Thread(target=create)
    create_thread.start()
    assert bootstrap_started.wait(timeout=10)

    p.shutdown()
    allow_failure.set()
    create_thread.join(timeout=5)

    assert len(result) == 1
    assert shutdown_client.killed
    assert p._eviction_tombstones == set()
    assert p._remote_ops_in_progress == set()


def test_capacity_keeps_slot_when_warm_eviction_kill_fails(monkeypatch):
    """An uncertain kill must not make room for a new VM."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    reconnect_client = FakeClient(sandbox_id="created-1")

    def fail_kill():
        raise RuntimeError("control plane unavailable")

    reconnect_client.kill = fail_kill
    fake_cls.connect_factory = lambda _sid, **_kw: reconnect_client

    sid1 = p.acquire("t1", user_id="u1")
    p.release(sid1)

    with pytest.raises(SandboxCapacityExceededError):
        p.acquire("t2", user_id="u2")

    assert len(fake_cls.create_calls) == 1
    assert reconnect_client.closed


def test_capacity_retries_tombstone_until_warm_vm_is_destroyed(monkeypatch):
    """A later confirmed eviction can release the retained capacity slot."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    sid1 = p.acquire("t1", user_id="u1")
    p.release(sid1)
    fake_cls.connect_factory = lambda _sid, **_kw: (_ for _ in ()).throw(RuntimeError("network down"))

    with pytest.raises(SandboxCapacityExceededError):
        p.acquire("t2", user_id="u2")

    reconnect_client = FakeClient(sandbox_id=sid1)
    fake_cls.connect_factory = lambda _sid, **_kw: reconnect_client
    sid2 = p.acquire("t2", user_id="u2")

    assert sid2 != sid1
    assert reconnect_client.killed
    assert p._eviction_tombstones == set()
    assert p._transitioning_slots == 0


def test_eviction_of_missing_sandbox_releases_local_capacity(monkeypatch):
    """A control-plane confirmed missing warm sandbox frees its local slot (#6540).

    The eviction sees a trusted not-found error from ``Sandbox.connect``, so
    the transitioning slot is released instead of being retained behind a
    tombstone that can never clear; the next acquire must succeed.
    """
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    sid = p.acquire("t1", user_id="u1")
    p.release(sid)

    def missing_sandbox(_sid, **_kw):
        raise RuntimeError(FakeCommandsAPI.NOT_FOUND_MSG)

    fake_cls.connect_factory = missing_sandbox

    sid2 = p.acquire("t2", user_id="u2")

    assert sid2 != sid
    assert p._eviction_tombstones == set()
    assert p._evictions_in_progress == set()
    assert p._transitioning_slots == 0


def test_tombstone_retry_of_missing_sandbox_frees_retained_slot(monkeypatch):
    """Retrying a retained tombstone against a confirmed-missing VM frees the slot exactly once."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    sid = p.acquire("t1", user_id="u1")
    p.release(sid)
    fake_cls.connect_factory = lambda _sid, **_kw: (_ for _ in ()).throw(RuntimeError("network down"))

    with pytest.raises(SandboxCapacityExceededError) as excinfo:
        p.acquire("t2", user_id="u2")
    # A state-unknown failure keeps the slot retained, and the error reports it.
    assert excinfo.value.transitioning == 1
    assert p._eviction_tombstones == {sid}
    assert p._transitioning_slots == 1

    fake_cls.connect_factory = lambda _sid, **_kw: (_ for _ in ()).throw(RuntimeError(FakeCommandsAPI.NOT_FOUND_MSG))
    assert p._evict_oldest_warm() == sid

    assert p._eviction_tombstones == set()
    assert p._evictions_in_progress == set()
    assert p._transitioning_slots == 0

    sid2 = p.acquire("t2", user_id="u2")
    assert sid2 != sid


def test_tombstone_eviction_has_one_retry_owner(monkeypatch):
    """Only one thread can retry a tombstone at a time."""
    p = _make_provider()
    _install_fake_sdk(monkeypatch, p)
    p._eviction_tombstones = {"a", "b"}
    p._transitioning_slots = 2
    p._evictions_in_progress = {"b"}

    reconnect_started = threading.Event()
    allow_reconnect = threading.Event()

    def slow_reconnect(_cls, sandbox_id):
        assert sandbox_id == "a"
        reconnect_started.set()
        assert allow_reconnect.wait(timeout=10)
        return None

    monkeypatch.setattr(p, "_reconnect_live_client", slow_reconnect)
    first = threading.Thread(target=p._evict_oldest_warm)
    first.start()
    assert reconnect_started.wait(timeout=10)

    assert p._evict_oldest_warm() is None
    allow_reconnect.set()
    first.join(timeout=5)

    assert p._eviction_tombstones == {"b"}
    assert p._transitioning_slots == 1


def test_shutdown_during_initial_eviction_reconnect_failure_tracks_vm(monkeypatch):
    """Shutdown must destroy a VM while its first eviction reconnects."""
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    p._warm_pool["warm-1"] = ("seed", time.monotonic())

    reconnect_started = threading.Event()
    allow_failure = threading.Event()
    shutdown_client = FakeClient(sandbox_id="warm-1")
    calls = 0

    def reconnect(_sid, **_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            reconnect_started.set()
            assert allow_failure.wait(timeout=10)
            raise RuntimeError("network down")
        return shutdown_client

    fake_cls.connect_factory = reconnect
    eviction = threading.Thread(target=p._evict_oldest_warm)
    eviction.start()
    assert reconnect_started.wait(timeout=10)

    p.shutdown()
    allow_failure.set()
    eviction.join(timeout=5)

    assert shutdown_client.killed
    assert p._warm_pool == {}
    assert p._eviction_tombstones == set()
    assert p._evictions_in_progress == set()


def test_shutdown_during_gone_sandbox_eviction_releases_slot_once(monkeypatch):
    """Shutdown racing a confirmed-missing eviction leaves no retained slot.

    The eviction's own cleanup must stay idempotent when shutdown has already
    cleared the bookkeeping sets: no double slot release, no resurrected
    tombstone.
    """
    p = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, p)
    p._warm_pool["warm-1"] = ("seed", time.monotonic())

    reconnect_started = threading.Event()
    allow_failure = threading.Event()
    calls = 0

    def reconnect(_sid, **_kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            reconnect_started.set()
            assert allow_failure.wait(timeout=10)
        raise RuntimeError(FakeCommandsAPI.NOT_FOUND_MSG)

    fake_cls.connect_factory = reconnect
    eviction = threading.Thread(target=p._evict_oldest_warm)
    eviction.start()
    assert reconnect_started.wait(timeout=10)

    p.shutdown()
    allow_failure.set()
    eviction.join(timeout=5)

    assert p._warm_pool == {}
    assert p._eviction_tombstones == set()
    assert p._evictions_in_progress == set()
    assert p._transitioning_slots == 0


def test_capacity_reset_uses_destructive_shutdown_semantics(monkeypatch):
    """reset() destroys tracked E2B resources and ends the provider."""
    p = _make_provider(replicas=1, overflow_policy="wait", acquire_timeout=30)
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="active")
    fake_cls.create_factory = lambda **_kwargs: client
    p.acquire("t1", user_id="u1")

    p._reserved_slots = 3
    p.reset()
    assert p._reserved_slots == 0
    assert p._shutdown_called
    assert client.killed
    assert client.closed


def test_capacity_reset_wakes_waiter_with_shutdown_error(monkeypatch):
    p = _make_provider(replicas=1, overflow_policy="wait", acquire_timeout=30)
    _install_fake_sdk(monkeypatch, p)
    p.acquire("t1", user_id="u1")
    result: list[Exception] = []
    started = threading.Event()

    def wait_for_capacity():
        started.set()
        try:
            p.acquire("t2", user_id="u2")
        except Exception as error:
            result.append(error)

    waiter = threading.Thread(target=wait_for_capacity)
    waiter.start()
    assert started.wait(timeout=10)
    time.sleep(0.1)

    p.reset()
    waiter.join(timeout=0.5)

    assert not waiter.is_alive()
    assert len(result) == 1
    assert isinstance(result[0], SandboxCapacityExceededError)
    assert result[0].reason == "shutdown"


def test_capacity_default_config_values():
    """Default config values are backward-compatible."""
    p = _make_provider()
    assert p._config["overflow_policy"] == "wait"
    assert p._config["acquire_timeout"] == 30
    assert p._config["burst_limit"] == 0


@pytest.mark.anyio
async def test_e2b_acquire_async_uses_dedicated_executor(monkeypatch):
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    p._acquire_executor = ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix="e2b-sandbox-acquire",
    )
    thread_names: list[str] = []

    def create_client(**_kwargs):
        thread_names.append(threading.current_thread().name)
        return FakeClient(sandbox_id="async-e2b")

    async def fail_to_thread(*_args, **_kwargs):
        raise AssertionError("E2B acquire must not use the default asyncio executor")

    fake_cls.create_factory = create_client
    monkeypatch.setattr(asyncio, "to_thread", fail_to_thread)

    try:
        sandbox_id = await p.acquire_async("t1", user_id="u1")
    finally:
        p.shutdown()
        p._acquire_executor.shutdown(wait=True, cancel_futures=True)

    assert sandbox_id == "async-e2b"
    assert thread_names == ["e2b-sandbox-acquire_0"]


@pytest.mark.anyio
async def test_e2b_acquire_async_propagates_each_request_trace(monkeypatch):
    from deerflow.trace_context import get_current_trace_id, request_trace_context

    p = _make_provider()
    sdk = _install_fake_sdk(monkeypatch, p)
    monkeypatch.setattr(p, "_skill_projection_mounts", lambda *_: [])
    seen = []

    def create(**_kwargs):
        seen.append(("create", get_current_trace_id()))
        client = FakeClient()
        client.set_timeout = lambda _seconds: seen.append(("reuse", get_current_trace_id()))
        return client

    sdk.create_factory = create
    try:
        with request_trace_context("first"):
            sid = await p.acquire_async("t1", user_id="u1")
        for trace in ("second", "third"):
            with request_trace_context(trace):
                assert await p.acquire_async("t1", user_id="u1") == sid
        assert seen == [("create", "first"), ("reuse", "second"), ("reuse", "third")]
    finally:
        p.shutdown()


@pytest.mark.anyio
async def test_e2b_acquire_async_reuses_live_vm_while_cold_callers_wait(monkeypatch):
    """A thread that already owns a VM is not queued behind cold callers (#9119)."""
    p = _make_provider(replicas=2, overflow_policy="wait", acquire_timeout=30)
    fake_cls = _install_fake_sdk(monkeypatch, p)
    # One worker: the cold caller parks it in the capacity wait below.
    p._acquire_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="e2b-sandbox-acquire")

    p.acquire("holder", user_id="u1")
    warm_id = p.acquire("warm", user_id="u1")
    creates_before = len(fake_cls.create_calls)

    cold_waiting = threading.Event()
    reserve_local_capacity = p._reserve_local_capacity

    def observe_capacity_wait(*args, **kwargs):
        cold_waiting.set()
        return reserve_local_capacity(*args, **kwargs)

    monkeypatch.setattr(p, "_reserve_local_capacity", observe_capacity_wait)

    cold = asyncio.create_task(p.acquire_async("cold", user_id="u1"))
    try:
        assert await asyncio.get_running_loop().run_in_executor(None, cold_waiting.wait, 5)

        assert await asyncio.wait_for(p.acquire_async("warm", user_id="u1"), timeout=5) == warm_id
        assert not cold.done()
        assert len(fake_cls.create_calls) == creates_before
        assert p._reserved_slots == 0
    finally:
        p.shutdown()
    with pytest.raises(SandboxCapacityExceededError):
        await asyncio.wait_for(cold, timeout=5)


class _SignallingExecutor(ThreadPoolExecutor):
    """A one-worker pool that signals when it picks up its first job."""

    def __init__(self, started: threading.Event) -> None:
        super().__init__(max_workers=1, thread_name_prefix="test-reuse")
        self._started = started

    def submit(self, fn, /, *args, **kwargs):
        def run():
            self._started.set()
            return fn(*args, **kwargs)

        return super().submit(run)


@pytest.mark.anyio
@pytest.mark.parametrize("shared_holder", [False, True], ids=["one-owner", "two-owners"])
async def test_lease_release_frees_capacity_when_another_scope_fills_serializer(monkeypatch, shared_holder):
    """A waiting scope must not prevent the sole slot's owner from releasing it."""
    provider = _make_provider(replicas=1, overflow_policy="wait", acquire_timeout=15)
    _install_fake_sdk(monkeypatch, provider)
    manager = SandboxLeaseManager(provider)
    waiting = threading.Event()
    wait = provider._capacity_cond.wait

    def observe_wait(*args, **kwargs):
        waiting.set()
        return wait(*args, **kwargs)

    monkeypatch.setattr(provider._capacity_cond, "wait", observe_wait)
    worker_busy = threading.Event()
    tasks = []
    resume_release = threading.Event()
    try:
        holder = await manager.acquire_ref_async("holder", "a", user_id="u")
        if shared_holder:
            other = await manager.acquire_ref_async("other-holder", "a", user_id="u")
            assert other.sandbox is holder.sandbox
        tasks.append(asyncio.create_task(manager.acquire_ref_async("first", "b", user_id="u")))
        assert await asyncio.to_thread(waiting.wait, 5)

        # The second B caller occupies the only lock worker behind the first.
        manager._serializer.executor.shutdown()
        manager._serializer._executor = _SignallingExecutor(worker_busy)
        tasks.append(asyncio.create_task(manager.acquire_ref_async("second", "b", user_id="u")))
        assert await asyncio.to_thread(worker_busy.wait, 5)

        if shared_holder:
            first_release_started = threading.Event()
            release_command_scope = holder.sandbox.release_command_scope

            def pause_first_release(owner_id):
                if owner_id == "holder":
                    first_release_started.set()
                    assert resume_release.wait(10)
                release_command_scope(owner_id)

            monkeypatch.setattr(holder.sandbox, "release_command_scope", pause_first_release)
        tasks.append(asyncio.create_task(manager.release_async("holder")))

        if shared_holder:
            # Make the second release request A's lock while the first holds it.
            assert await asyncio.to_thread(first_release_started.wait, 5)
            loop = asyncio.get_running_loop()
            second_release_waiting = asyncio.Event()
            checkout = manager._serializer._checkout

            def observe_second_release(key):
                if key == ("u", "a"):
                    loop.call_soon_threadsafe(second_release_waiting.set)
                return checkout(key)

            monkeypatch.setattr(manager._serializer, "_checkout", observe_second_release)
            tasks.append(asyncio.create_task(manager.release_async("other-holder")))
            await asyncio.wait_for(second_release_waiting.wait(), timeout=5)
            resume_release.set()

        _, pending = await asyncio.wait(tasks, timeout=5)
        assert not pending, "A's final release must make capacity available to both B callers"
        results = await asyncio.gather(*tasks)
        assert results[0].sandbox_id == results[1].sandbox_id
        assert manager.binding_for("holder") is None
        if shared_holder:
            assert manager.binding_for("other-holder") is None
    finally:
        resume_release.set()
        provider.shutdown()
        await asyncio.gather(*tasks, return_exceptions=True)
        manager.close()


@pytest.mark.anyio
async def test_e2b_reuse_probe_never_queues_behind_a_busy_thread_key(monkeypatch):
    """A held thread key must not fill the reuse pool and starve other threads.

    A cold acquire holds its thread's serializer through the capacity wait, so
    a blocking reuse probe would let a few same-key callers occupy every reuse
    worker; an unrelated healthy VM would then wait behind them.
    """
    p = _make_provider(replicas=2, overflow_policy="wait", acquire_timeout=2)
    _install_fake_sdk(monkeypatch, p)
    holder_id = p.acquire("holder", user_id="u1")
    p.acquire("warm", user_id="u1")

    probe_started = threading.Event()
    original_reuse_executor = p._reuse_executor
    p._reuse_executor = _SignallingExecutor(probe_started)
    original_reuse_executor.shutdown(wait=False, cancel_futures=True)

    busy_key = p._thread_key("busy", "u1")
    key_held = threading.Event()
    release_key = threading.Event()

    def hold_busy_key():
        with p._acquire_serializer.hold(busy_key):
            key_held.set()
            release_key.wait(20)

    key_holder = threading.Thread(target=hold_busy_key, daemon=True)
    key_holder.start()
    loop = asyncio.get_running_loop()
    assert await loop.run_in_executor(None, key_held.wait, 5)

    busy = asyncio.create_task(p.acquire_async("busy", user_id="u1"))
    try:
        # The busy key's probe owns the only reuse worker from here on.
        assert await loop.run_in_executor(None, probe_started.wait, 5)
        assert await asyncio.wait_for(p.acquire_async("holder", user_id="u1"), timeout=5) == holder_id
        release_key.set()
        key_holder.join(5)
        with pytest.raises(SandboxCapacityExceededError):
            await asyncio.wait_for(busy, timeout=10)
    finally:
        busy.cancel()
        release_key.set()
        key_holder.join(5)
        p.shutdown()


# ── Race-condition regression tests ──────────────────────────────────────


def test_capacity_release_holds_slot_during_transition(monkeypatch):
    """replicas=1. T1 releases sb1 (slow sync). T2 acquires → reject."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    _install_fake_sdk(monkeypatch, p)

    sid1 = p.acquire("t1", user_id="u1")

    sync_started = threading.Event()
    allow_sync = threading.Event()

    def slow_sync(*_args, **_kwargs):
        sync_started.set()
        assert allow_sync.wait(timeout=10)

    monkeypatch.setattr(p, "_sync_outputs_to_host", slow_sync)

    result: list[str | Exception] = []

    def do_acquire():
        try:
            result.append(p.acquire("t2", user_id="u2"))
        except Exception as e:
            result.append(e)

    release_thread = threading.Thread(target=p.release, args=(sid1,))
    release_thread.start()
    assert sync_started.wait(timeout=10), "release must enter sync"

    t = threading.Thread(target=do_acquire)
    t.start()
    t.join(timeout=2)

    allow_sync.set()
    release_thread.join(timeout=2)

    assert isinstance(result[0], SandboxCapacityExceededError), f"expected reject, got {result[0]!r}"
    assert len(p._sandboxes) + len(p._warm_pool) <= p._capacity_limit()


def test_capacity_reclaim_holds_slot_during_transition(monkeypatch):
    """replicas=1. T1 reclaims warm sb (slow reconnect). T2 acquires → reject."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    sid1 = p.acquire("t1", user_id="u1")
    p.release(sid1)

    reconnect_started = threading.Event()
    allow_reconnect = threading.Event()
    original_connect = fake_cls.connect_factory

    def slow_connect(sid, **kw):
        reconnect_started.set()
        assert allow_reconnect.wait(timeout=10)
        return original_connect(sid, **kw)

    fake_cls.connect_factory = slow_connect

    result: list[str | Exception] = []

    def do_acquire():
        try:
            result.append(p.acquire("t2", user_id="u2"))
        except Exception as e:
            result.append(e)

    reclaim_thread = threading.Thread(target=p._reclaim_warm_pool_sandbox, args=("t1",), kwargs={"user_id": "u1"})
    reclaim_thread.start()
    assert reconnect_started.wait(timeout=10), "reclaim must enter reconnect"

    t = threading.Thread(target=do_acquire)
    t.start()
    t.join(timeout=2)

    allow_reconnect.set()
    reclaim_thread.join(timeout=2)

    assert isinstance(result[0], SandboxCapacityExceededError), f"expected reject during reclaim, got {result[0]!r}"


def test_capacity_shutdown_wakes_waiter_with_error(monkeypatch):
    """Waiter blocked on capacity must raise on shutdown, not create VM."""
    p = _make_provider(replicas=1, overflow_policy="wait", acquire_timeout=30)
    fake_cls = _install_fake_sdk(monkeypatch, p)

    p.acquire("t1", user_id="u1")

    result: list[Exception | None] = []
    started = threading.Event()

    def waiter():
        started.set()
        try:
            p.acquire("t2", user_id="u2")
        except Exception as e:
            result.append(e)

    t = threading.Thread(target=waiter)
    t.start()
    assert started.wait(timeout=10)

    time.sleep(0.2)
    p.shutdown()
    t.join(timeout=5)

    assert len(result) == 1
    assert isinstance(result[0], SandboxCapacityExceededError)
    assert "shutting down" in str(result[0]).lower()
    assert len(fake_cls.create_calls) == 1


def test_capacity_create_aborted_by_shutdown_kills_vm(monkeypatch):
    """shutdown after create() but before commit: kill VM, raise error."""
    p = _make_provider(replicas=2, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    created_client: FakeClient | None = None
    create_returned = threading.Event()
    allow_commit = threading.Event()

    def intercept_create(**kw):
        nonlocal created_client
        c = FakeClient(sandbox_id="sb-shutdown-race")
        created_client = c
        create_returned.set()
        assert allow_commit.wait(timeout=10)
        return c

    fake_cls.create_factory = intercept_create

    result: list[str | Exception] = []

    def do_acquire():
        try:
            result.append(p.acquire("t1", user_id="u1"))
        except Exception as e:
            result.append(e)

    t = threading.Thread(target=do_acquire)
    t.start()
    assert create_returned.wait(timeout=10)

    p.shutdown()
    allow_commit.set()
    t.join(timeout=5)

    assert len(result) == 1
    assert isinstance(result[0], SandboxCapacityExceededError)
    assert created_client is not None
    assert created_client.killed, "VM must be killed when shutdown aborts create"


def test_capacity_create_aborted_by_shutdown_retries_failed_kill(monkeypatch):
    """A transient kill failure must not orphan a VM created during shutdown."""
    p = _make_provider(replicas=2, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    created_client = FakeClient(sandbox_id="sb-shutdown-retry")
    created_client.kill = MagicMock(side_effect=RuntimeError("control plane unavailable"))
    retry_client = FakeClient(sandbox_id=created_client.sandbox_id)
    fake_cls.connect_factory = lambda _sid, **_kwargs: retry_client
    create_returned = threading.Event()
    allow_create_return = threading.Event()

    def intercept_create(**_kwargs):
        create_returned.set()
        assert allow_create_return.wait(timeout=10)
        return created_client

    fake_cls.create_factory = intercept_create
    result: list[Exception] = []

    def do_acquire():
        try:
            p.acquire("t1", user_id="u1")
        except Exception as error:
            result.append(error)

    acquire_thread = threading.Thread(target=do_acquire)
    acquire_thread.start()
    assert create_returned.wait(timeout=10)

    p.shutdown()
    allow_create_return.set()
    acquire_thread.join(timeout=5)

    assert len(result) == 1
    assert isinstance(result[0], SandboxCapacityExceededError)
    assert retry_client.killed
    assert retry_client.closed


def test_capacity_create_aborted_by_shutdown_tracks_uncertain_cleanup(monkeypatch):
    """A persistent cleanup failure must keep the remote VM ID visible."""
    p = _make_provider(replicas=2, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    created_client = FakeClient(sandbox_id="sb-shutdown-uncertain")
    created_client.kill = MagicMock(side_effect=RuntimeError("control plane unavailable"))
    fake_cls.connect_factory = lambda _sid, **_kwargs: (_ for _ in ()).throw(RuntimeError("network unavailable"))
    create_returned = threading.Event()
    allow_create_return = threading.Event()

    def intercept_create(**_kwargs):
        create_returned.set()
        assert allow_create_return.wait(timeout=10)
        return created_client

    fake_cls.create_factory = intercept_create
    result: list[Exception] = []

    def do_acquire():
        try:
            p.acquire("t1", user_id="u1")
        except Exception as error:
            result.append(error)

    acquire_thread = threading.Thread(target=do_acquire)
    acquire_thread.start()
    assert create_returned.wait(timeout=10)

    p.shutdown()
    allow_create_return.set()
    acquire_thread.join(timeout=5)

    assert len(result) == 1
    assert "could not confirm cleanup" in str(result[0])
    assert p._remote_ops_in_progress == {created_client.sandbox_id}


def test_capacity_concurrent_different_threads_only_one_creates(monkeypatch):
    """replicas=1. Two threads for different users/threads → exactly 1 create."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    create_count = 0
    create_lock = threading.Lock()
    create_started = threading.Event()
    allow_first_create = threading.Event()

    def counted_create(**kw):
        nonlocal create_count
        with create_lock:
            create_count += 1
            if create_count == 1:
                create_started.set()
                assert allow_first_create.wait(timeout=10)
        return FakeClient(sandbox_id=f"sb-{create_count}")

    fake_cls.create_factory = counted_create

    results: list[str | Exception] = []
    barrier = threading.Barrier(2, timeout=5)

    def worker_a():
        barrier.wait()
        try:
            results.append(p.acquire("t-a", user_id="u-a"))
        except Exception as e:
            results.append(e)

    def worker_b():
        barrier.wait()
        time.sleep(0.1)
        try:
            results.append(p.acquire("t-b", user_id="u-b"))
        except Exception as e:
            results.append(e)

    ta = threading.Thread(target=worker_a)
    tb = threading.Thread(target=worker_b)
    ta.start()
    tb.start()
    assert create_started.wait(timeout=10)

    tb.join(timeout=5)
    allow_first_create.set()
    ta.join(timeout=5)

    assert create_count == 1, f"expected 1 create, got {create_count}"
    assert len(results) == 2
    sids = [r for r in results if isinstance(r, str)]
    errs = [r for r in results if isinstance(r, Exception)]
    assert len(sids) == 1, f"expected 1 successful acquire, got {len(sids)}"
    assert len(errs) == 1
    assert isinstance(errs[0], SandboxCapacityExceededError)


def test_shutdown_during_release_does_not_repopulate_warm_pool(monkeypatch):
    """release in flight when shutdown fires must kill the VM, not park it."""
    p = _make_provider(replicas=2, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="sb-release-shutdown")
    fake_cls.create_factory = lambda **_kw: client

    sid1 = p.acquire("t1", user_id="u1")

    sync_entered = threading.Event()
    allow_sync = threading.Event()

    def slow_sync(*_args, **_kwargs):
        sync_entered.set()
        assert allow_sync.wait(timeout=10)

    monkeypatch.setattr(p, "_sync_outputs_to_host", slow_sync)

    release_done = threading.Event()

    def do_release():
        p.release(sid1)
        release_done.set()

    t = threading.Thread(target=do_release)
    t.start()
    assert sync_entered.wait(timeout=10)

    p.shutdown()
    allow_sync.set()
    t.join(timeout=5)

    assert release_done.is_set()
    assert sid1 not in p._warm_pool, "must not park in warm pool after shutdown"
    assert client.killed, "release must kill its saved client after shutdown"


def test_shutdown_during_release_close_kills_published_warm_vm(monkeypatch):
    """Shutdown must find a released VM before its client transport closes."""
    p = _make_provider(replicas=2, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="sb-release-close-race")
    fake_cls.create_factory = lambda **_kw: client
    sid = p.acquire("t1", user_id="u1")

    close_started = threading.Event()
    allow_close = threading.Event()

    def slow_close():
        client.closed = True
        close_started.set()
        assert allow_close.wait(timeout=10)

    def fail_kill_after_close():
        if client.closed:
            raise RuntimeError("transport closed")
        client.killed = True

    client.close = slow_close
    client.kill = fail_kill_after_close
    shutdown_client = FakeClient(sandbox_id=sid)
    fake_cls.connect_factory = lambda _sid, **_kw: shutdown_client

    release_thread = threading.Thread(target=p.release, args=(sid,))
    release_thread.start()
    assert close_started.wait(timeout=10)

    shutdown_thread = threading.Thread(target=p.shutdown)
    shutdown_thread.start()
    shutdown_thread.join(timeout=2)
    allow_close.set()
    release_thread.join(timeout=5)

    assert shutdown_client.killed


def test_release_keeps_parked_vm_reclaimable_during_client_close(monkeypatch):
    """A concurrent acquire must not evict a VM because release counts it twice."""
    p = _make_provider(replicas=2, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    first_client = FakeClient(sandbox_id="sb-first")
    second_client = FakeClient(sandbox_id="sb-second")
    created_clients = iter((first_client, second_client))
    fake_cls.create_factory = lambda **_kwargs: next(created_clients)

    first_sid = p.acquire("t1", user_id="u1")
    close_started = threading.Event()
    allow_close = threading.Event()

    def slow_close():
        close_started.set()
        assert allow_close.wait(timeout=10)
        first_client.closed = True

    first_client.close = slow_close
    release_thread = threading.Thread(target=p.release, args=(first_sid,))
    release_thread.start()
    assert close_started.wait(timeout=10)

    assert p.acquire("t2", user_id="u2") == "sb-second"
    allow_close.set()
    release_thread.join(timeout=5)

    assert p.acquire("t1", user_id="u1") == first_sid


def test_shutdown_during_reclaim_does_not_register_active(monkeypatch):
    """reclaim in flight when shutdown fires must kill the VM, not register."""
    p = _make_provider(replicas=2, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    sid1 = p.acquire("t1", user_id="u1")
    p.release(sid1)

    reconnect_entered = threading.Event()
    allow_reconnect = threading.Event()
    original_connect = fake_cls.connect_factory

    def slow_connect(sid, **kw):
        reconnect_entered.set()
        assert allow_reconnect.wait(timeout=2)
        return original_connect(sid, **kw)

    fake_cls.connect_factory = slow_connect

    result: list[str | None] = []

    def do_reclaim():
        result.append(p._reclaim_warm_pool_sandbox("t1", user_id="u1"))

    t = threading.Thread(target=do_reclaim)
    t.start()
    assert reconnect_entered.wait(timeout=10)

    p.shutdown()
    allow_reconnect.set()
    t.join(timeout=5)

    assert result == [None], "reclaim must return None after shutdown"
    assert sid1 not in p._sandboxes, "must not register active after shutdown"


def test_shutdown_during_bootstrap_does_not_commit(monkeypatch):
    """create in bootstrap when shutdown fires must kill, not commit."""
    p = _make_provider(replicas=2, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)

    client = FakeClient(sandbox_id="sb-bootstrap-shutdown")
    fake_cls.create_factory = lambda **kw: client

    bootstrap_entered = threading.Event()
    allow_bootstrap = threading.Event()

    original_bootstrap = p._bootstrap_sandbox_paths

    def slow_bootstrap(c):
        bootstrap_entered.set()
        assert allow_bootstrap.wait(timeout=10)
        return original_bootstrap(c)

    monkeypatch.setattr(p, "_bootstrap_sandbox_paths", slow_bootstrap)

    result: list[str | Exception] = []

    def do_acquire():
        try:
            result.append(p.acquire("t1", user_id="u1"))
        except Exception as e:
            result.append(e)

    t = threading.Thread(target=do_acquire)
    t.start()
    assert bootstrap_entered.wait(timeout=10)

    p.shutdown()
    allow_bootstrap.set()
    t.join(timeout=5)

    assert len(result) == 1
    assert isinstance(result[0], SandboxCapacityExceededError)
    assert "sb-bootstrap-shutdown" not in p._sandboxes
    assert client.killed, "VM must be killed"


def test_discovery_reports_busy_capacity_without_killing_remote_vm(monkeypatch):
    """Discovery must report a full provider without destroying the remote VM."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    discovered_client = FakeClient(sandbox_id="sb-remote")
    fake_cls.connect_factory = lambda _sid, **_kw: discovered_client
    bootstrap = MagicMock()
    monkeypatch.setattr(p, "_bootstrap_sandbox_paths", bootstrap)

    # Fill the single slot.
    p.acquire("t1", user_id="u1")
    bootstrap.reset_mock()

    # Discovery finds a matching sandbox.
    fake_cls.list_return = [
        SimpleNamespace(
            sandbox_id="sb-remote",
            metadata={
                "deer_flow_provider": "e2b_sandbox_provider",
                "deer_flow_user": "u2",
                "deer_flow_thread": "t2",
                "deer_flow_skills_root": "/mnt/skills",
            },
        )
    ]

    with pytest.raises(SandboxCapacityExceededError):
        p._discover_remote_sandbox("t2", user_id="u2")

    assert "sb-remote" not in p._sandboxes
    bootstrap.assert_not_called()
    assert not discovered_client.killed
    assert discovered_client.closed


def test_discovery_reports_shutdown_without_killing_remote_vm(monkeypatch, caplog):
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="sb-remote")
    fake_cls.connect_factory = lambda _sid, **_kw: client
    fake_cls.list_return = [
        SimpleNamespace(
            sandbox_id=client.sandbox_id,
            metadata={
                "deer_flow_provider": "e2b_sandbox_provider",
                "deer_flow_user": "u1",
                "deer_flow_thread": "t1",
                "deer_flow_skills_root": "/mnt/skills",
            },
        )
    ]
    p._shutdown_called = True

    with caplog.at_level("INFO"), pytest.raises(SandboxCapacityExceededError) as error:
        p._discover_remote_sandbox("t1", user_id="u1")

    assert error.value.reason == "shutdown"
    assert "shutting down" in caplog.text
    assert "capacity is full" not in caplog.text
    assert not client.killed
    assert client.closed


def test_discovery_bootstrap_kill_failure_retains_reserved_slot(monkeypatch):
    """Discovery keeps capacity when bootstrap cleanup cannot destroy the VM."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(
        sandbox_id="discovery-bootstrap-failure",
        commands=FakeCommandsAPI(
            [
                SimpleNamespace(stdout="ok", stderr="", exit_code=0),
                SimpleNamespace(stdout="", stderr="bootstrap failed", exit_code=1),
            ]
        ),
    )
    client.kill = MagicMock(side_effect=RuntimeError("kill failed"))
    fake_cls.connect_factory = lambda _sid, **_kw: client
    fake_cls.list_return = [
        SimpleNamespace(
            sandbox_id=client.sandbox_id,
            metadata={
                "deer_flow_provider": "e2b_sandbox_provider",
                "deer_flow_user": "u1",
                "deer_flow_thread": "t1",
                "deer_flow_skills_root": "/mnt/skills",
            },
        )
    ]

    assert p._discover_remote_sandbox("t1", user_id="u1") is None

    assert p._eviction_tombstones == {client.sandbox_id}
    assert p._reserved_slots == 0
    assert p._transitioning_slots == 1
    assert p._remote_ops_in_progress == set()


def test_shutdown_does_not_retry_kill_for_unowned_discovery_vm(monkeypatch):
    """Shutdown does not claim an unowned discovery VM after cleanup fails."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="discovery-bootstrap-race")
    client.kill = MagicMock(side_effect=RuntimeError("kill failed"))
    shutdown_client = FakeClient(sandbox_id=client.sandbox_id)
    connect_calls = 0

    def reconnect(_sid, **_kw):
        nonlocal connect_calls
        connect_calls += 1
        return client if connect_calls == 1 else shutdown_client

    fake_cls.connect_factory = reconnect
    fake_cls.list_return = [
        SimpleNamespace(
            sandbox_id=client.sandbox_id,
            metadata={
                "deer_flow_provider": "e2b_sandbox_provider",
                "deer_flow_user": "u1",
                "deer_flow_thread": "t1",
                "deer_flow_skills_root": "/mnt/skills",
            },
        )
    ]
    bootstrap_started = threading.Event()
    allow_failure = threading.Event()

    def slow_bootstrap(_client):
        bootstrap_started.set()
        assert allow_failure.wait(timeout=10)
        raise RuntimeError("bootstrap failed")

    monkeypatch.setattr(p, "_bootstrap_sandbox_paths", slow_bootstrap)
    result: list[str | None] = []
    discovery = threading.Thread(
        target=lambda: result.append(p._discover_remote_sandbox("t1", user_id="u1")),
    )
    discovery.start()
    assert bootstrap_started.wait(timeout=10)

    p.shutdown()
    allow_failure.set()
    discovery.join(timeout=5)

    assert result == [None]
    assert not shutdown_client.killed
    assert connect_calls == 1
    assert p._eviction_tombstones == set()
    assert p._remote_ops_in_progress == set()
    assert p._unowned_remote_ops_in_progress == set()


def test_shutdown_during_discovery_does_not_kill_unowned_vm(monkeypatch):
    """Shutdown closes discovery clients without killing unowned remote VMs."""
    p = _make_provider(replicas=1, overflow_policy="reject")
    fake_cls = _install_fake_sdk(monkeypatch, p)
    client = FakeClient(sandbox_id="sb-discovery-shutdown")
    fake_cls.connect_factory = lambda _sid, **_kw: client
    fake_cls.list_return = [
        SimpleNamespace(
            sandbox_id=client.sandbox_id,
            metadata={
                "deer_flow_provider": "e2b_sandbox_provider",
                "deer_flow_user": "u1",
                "deer_flow_thread": "t1",
                "deer_flow_skills_root": "/mnt/skills",
            },
        )
    ]

    reserved = threading.Event()
    allow_commit = threading.Event()
    reserve_capacity = p._reserve_capacity

    def pause_after_reserve(
        thread_id,
        user_id,
        *,
        remote_id=None,
        remote_owned=True,
    ):
        reservation = reserve_capacity(
            thread_id,
            user_id,
            remote_id=remote_id,
            remote_owned=remote_owned,
        )
        reserved.set()
        assert allow_commit.wait(timeout=10)
        return reservation

    monkeypatch.setattr(p, "_reserve_capacity", pause_after_reserve)
    result: list[str | None] = []
    thread = threading.Thread(
        target=lambda: result.append(p._discover_remote_sandbox("t1", user_id="u1")),
    )
    thread.start()
    assert reserved.wait(timeout=10)

    p.shutdown()
    allow_commit.set()
    thread.join(timeout=5)

    assert result == [None]
    assert not client.killed
    assert client.closed
    assert p._sandboxes == {}
    assert p._reserved_slots == 0


def test_stable_seed_matches_shared_identity():
    from deerflow.sandbox.identity import derive_sandbox_scope_token

    provider = _make_provider(skills_container_path="/custom-skills")
    base_scope = derive_sandbox_scope_token(user_id="u-1", thread_id="t-1")
    expected = hashlib.sha256(
        f"{base_scope}\0/custom-skills".encode(),
    ).hexdigest()[:16]

    assert provider._stable_seed("t-1", "u-1") == expected


def test_evict_oldest_warm_cleans_mount_result(monkeypatch):
    provider = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, provider)
    client = FakeClient(sandbox_id="sb-warm")
    fake_cls.connect_factory = lambda _sid, **_kw: client
    provider._warm_pool["sb-warm"] = ("seed", 12345.0)
    provider._mount_results["sb-warm"] = MountUploadResult(
        truncated=True,
        reason="byte budget",
        attempted_files=8,
        attempted_bytes=4000,
        completed_files=5,
        completed_bytes=2500,
    )
    provider._kill_client = MagicMock(return_value=None)

    assert provider._evict_oldest_warm() == "sb-warm"
    assert "sb-warm" not in provider._mount_results


def test_reuse_evicts_dead_sandbox_cleans_mount_result():
    provider = _make_provider()
    sandbox = _make_sandbox(FakeClient(), sandbox_id="sb-dead")
    sandbox._dead = True
    provider._sandboxes["sb-dead"] = sandbox
    provider._thread_sandboxes[provider._thread_key("t1", "u1")] = "sb-dead"
    provider._mount_results["sb-dead"] = MountUploadResult(
        truncated=True,
        reason="time budget 120s",
        attempted_files=0,
        attempted_bytes=0,
        completed_files=0,
        completed_bytes=0,
    )

    provider._reuse_in_process_sandbox("t1", user_id="u1")

    assert "sb-dead" not in provider._mount_results


def test_reclaim_warm_pool_cleans_mount_result_on_reconnect_failure(monkeypatch):
    provider = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, provider)

    def fail_connect(_sandbox_id, **_kwargs):
        raise RuntimeError("404 Not Found")

    fake_cls.connect_factory = fail_connect
    provider._warm_pool["sb-broken"] = (provider._stable_seed("t1", "u1"), 12345.0)
    provider._mount_results["sb-broken"] = MountUploadResult(
        truncated=False,
        reason=None,
        attempted_files=0,
        attempted_bytes=0,
        completed_files=0,
        completed_bytes=0,
    )

    provider._reclaim_warm_pool_sandbox("t1", user_id="u1")

    assert "sb-broken" not in provider._mount_results


def test_reclaim_warm_pool_cleans_mount_result_on_dead_entry(monkeypatch):
    provider = _make_provider()
    fake_cls = _install_fake_sdk(monkeypatch, provider)
    client = FakeClient(sandbox_id="sb-zombie", commands=FakeCommandsAPI([FakeCommandsAPI.GONE]))
    fake_cls.connect_factory = lambda _sandbox_id, **_kwargs: client
    provider._warm_pool["sb-zombie"] = (provider._stable_seed("t1", "u1"), 12345.0)
    provider._mount_results["sb-zombie"] = MountUploadResult(
        truncated=True,
        reason="file count cap",
        attempted_files=0,
        attempted_bytes=0,
        completed_files=0,
        completed_bytes=0,
    )

    provider._reclaim_warm_pool_sandbox("t1", user_id="u1")

    assert "sb-zombie" not in provider._mount_results


def test_forget_local_sandbox_cleans_mount_result():
    provider = _make_provider()
    provider._sandboxes["sb-peer"] = _make_sandbox(FakeClient(), sandbox_id="sb-peer")
    provider._mount_results["sb-peer"] = MountUploadResult(
        truncated=False,
        reason=None,
        attempted_files=0,
        attempted_bytes=0,
        completed_files=0,
        completed_bytes=0,
    )

    provider._forget_local_sandbox("sb-peer")

    assert "sb-peer" not in provider._mount_results
    assert "sb-peer" not in provider._sandboxes


def test_mount_upload_deadline_none_returns_default():
    mod = importlib.import_module("deerflow.community.e2b_sandbox.e2b_sandbox_provider")

    def option(name, default=None):
        return None if name == "mount_upload_deadline_seconds" else default

    assert mod.E2BSandboxProvider._resolve_mount_upload_deadline(option) == mod._MOUNT_PASS_DEADLINE_SECONDS


def test_mount_upload_result_is_frozen():
    result = MountUploadResult(
        truncated=False,
        reason=None,
        attempted_files=0,
        attempted_bytes=0,
        completed_files=0,
        completed_bytes=0,
    )

    with pytest.raises(FrozenInstanceError):
        result.truncated = True  # type: ignore[misc]


def test_list_dir_preserves_trailing_space_in_filename():
    # "notes.txt " (trailing space) is a legal Linux filename; find prints it
    # verbatim, one entry per line, so a per-line strip() corrupts the name and
    # every follow-up file API call on the listed path misses the real file.
    listing = SimpleNamespace(stdout="/home/user/notes.txt \n/home/user/sub\n\n__DF_FIND_STATUS__:0\n", stderr="", exit_code=0)
    client = FakeClient(commands=FakeCommandsAPI([listing]))
    sb = _make_sandbox(client)

    assert sb.list_dir("/home/user") == ["/mnt/user-data/notes.txt ", "/mnt/user-data/sub"]


def test_list_dir_raises_when_command_fails():
    client = FakeClient(commands=FakeCommandsAPI([FakeCommandsAPI.GONE]))
    sb = _make_sandbox(client)

    with pytest.raises(OSError, match="Failed to list_dir"):
        sb.list_dir("/home/user")


def test_list_dir_raises_when_client_closed():
    sb = _make_sandbox(FakeClient())
    sb.close()

    with pytest.raises(RuntimeError, match="closed"):
        sb.list_dir("/home/user")


@pytest.mark.parametrize("marker, error", [("missing", FileNotFoundError), ("1", OSError)])
def test_list_dir_classifies_empty_failure(marker, error):
    # The listing script exits 1 for both; the SDK raises CommandExitException,
    # whose stdout still carries the status marker the parser classifies by.
    client = FakeClient(commands=FakeCommandsAPI([_raise_exit(f"\n__DF_FIND_STATUS__:{marker}\n", "", 1)]))
    sb = _make_sandbox(client)

    with pytest.raises(error) as exc:
        sb.list_dir("/home/user/missing")
    assert type(exc.value) is error


def test_list_dir_returns_entries_when_head_truncation_exits_141():
    """``head`` closing the pipe on a large listing kills ``find`` with SIGPIPE
    (141), a successful truncation. The SDK raises for the nonzero exit; the
    listing must still be returned, not surface as ``OSError``."""
    stdout = "/home/user\n/home/user/a\n/home/user/b\n\n__DF_FIND_STATUS__:141\n"
    client = FakeClient(commands=FakeCommandsAPI([_raise_exit(stdout, "", 141)]))
    sb = _make_sandbox(client)

    assert sb.list_dir("/home/user") == ["/mnt/user-data", "/mnt/user-data/a", "/mnt/user-data/b"]


def test_list_dir_raises_oserror_when_find_exit_is_not_missing_path():
    client = FakeClient(commands=FakeCommandsAPI([_raise_exit("", "", 127)]))
    sb = _make_sandbox(client)

    with pytest.raises(OSError, match="exited with code 127"):
        sb.list_dir("/home/user")


def test_list_dir_uses_find_H_to_dereference_start_point():
    # find defaults to -P, so a symlink start point (E2B /mnt/acp-workspace)
    # would produce empty stdout and raise FileNotFoundError without -H.
    listing = SimpleNamespace(stdout="/mnt/acp-workspace\n\n__DF_FIND_STATUS__:0\n", stderr="", exit_code=0)
    commands = FakeCommandsAPI([listing])
    sb = _make_sandbox(FakeClient(commands=commands))

    assert sb.list_dir("/mnt/acp-workspace") == ["/mnt/acp-workspace"]
    assert commands.calls and "find -H " in commands.calls[0]


def test_glob_preserves_trailing_space_in_filename():
    listing = SimpleNamespace(stdout=_search_stdout("/home/user/notes.txt \n"), stderr="", exit_code=0)
    client = FakeClient(commands=FakeCommandsAPI([listing]))
    sb = _make_sandbox(client)

    matches, truncated = sb.glob("/home/user", "notes*")

    assert matches == ["/mnt/user-data/notes.txt "]
    assert truncated is False


def test_resolve_access_control_path_maps_virtual_paths_back_to_the_home():
    """The disabled-skill filter compares against skills.container_path, which
    uses the sandbox-internal home spelling, not the virtual prefix."""
    sb = _make_sandbox(FakeClient())

    assert sb.resolve_access_control_path("/mnt/user-data/skills/public/demo/SKILL.md") == "/home/user/skills/public/demo/SKILL.md"
    assert sb.resolve_access_control_path("/home/user/skills/public/demo/SKILL.md") == "/home/user/skills/public/demo/SKILL.md"
    assert sb.resolve_access_control_path("/mnt/skills/public/demo/SKILL.md") == "/mnt/skills/public/demo/SKILL.md"


def test_disabled_skill_filter_resolves_the_e2b_virtual_alias(monkeypatch):
    """The provider mapping and the tools filter must agree on the spelling:
    a result reported under the virtual prefix is checked against the backing
    home path the configured skills root uses."""
    from deerflow.sandbox import tools as sandbox_tools

    sb = _make_sandbox(FakeClient())
    monkeypatch.setattr(sandbox_tools, "_get_skills_container_path", lambda: "/home/user/skills")
    monkeypatch.setattr(sandbox_tools, "_is_disabled_skill_path", lambda path, user_id=None: "secret-skill" in path)

    kept = sandbox_tools._drop_disabled_skill_paths(
        [
            "/mnt/user-data/skills/public/secret-skill/SKILL.md",
            "/mnt/user-data/skills/public/open-skill/SKILL.md",
        ],
        sandbox=sb,
    )

    assert kept == ["/mnt/user-data/skills/public/open-skill/SKILL.md"]


@pytest.mark.parametrize("missing_exc", [FileNotFoundError, FileNotFoundException])
def test_append_creates_file_when_file_does_not_exist(missing_exc):
    # Append has no native write mode, so a missing file must still create one
    # containing only the new fragment. Both the e2b SDK exception and the
    # stdlib one used by FakeFilesAPI / compatible clients count as not-found.
    class MissingFilesAPI(FakeFilesAPI):
        def read(self, path: str, *, format: str | None = None):
            self.read_calls.append((path, format))
            raise missing_exc(path)

    files = MissingFilesAPI()
    sb = _make_sandbox(FakeClient(files=files))

    sb.write_file("/mnt/user-data/outputs/report.txt", "conclusion", append=True)

    assert files.write_calls == [("/home/user/outputs/report.txt", b"conclusion")]


def test_append_does_not_overwrite_when_read_fails(caplog):
    # If the pre-read fails for any reason other than not-found, we cannot
    # confirm the existing contents. Continuing would write only the tail and
    # destroy the original file. Fail closed: raise, and never call write.
    existing = b"important report body"

    class TimeoutFilesAPI(FakeFilesAPI):
        def read(self, path: str, *, format: str | None = None):
            self.read_calls.append((path, format))
            raise TimeoutException("read timed out")

    files = TimeoutFilesAPI(store={"/home/user/outputs/report.txt": existing})
    sb = _make_sandbox(FakeClient(files=files))

    with caplog.at_level("ERROR"), pytest.raises(TimeoutException, match="read timed out"):
        sb.write_file("/mnt/user-data/outputs/report.txt", "conclusion", append=True)

    assert files.write_calls == []
    assert files.store["/home/user/outputs/report.txt"] == existing
    assert "refusing to overwrite" in caplog.text
    assert "Failed to write file" not in caplog.text


def test_append_accumulates_existing_content():
    # The rewrite exists to keep read-modify-write. If someone later drops
    # `existing` and writes only the tail, the not-found / fail-closed tests
    # would still pass.
    files = FakeFilesAPI(store={"/home/user/outputs/report.txt": b"hello"})
    sb = _make_sandbox(FakeClient(files=files))

    sb.write_file("/mnt/user-data/outputs/report.txt", " world", append=True)

    assert files.write_calls == [("/home/user/outputs/report.txt", b"hello world")]


def test_append_preserves_non_utf8_preimage_bytes():
    # A text pre-read returns httpx's r.text, which decodes with
    # errors="replace", and the write re-encodes the str, so appending to a
    # file that holds non-UTF-8 bytes used to rewrite the original bytes as
    # U+FFFD. The pre-image must be read and written as bytes instead.
    original = b"binary\xff\xfepayload"
    files = FakeFilesAPI(store={"/home/user/outputs/report.bin": original})
    sb = _make_sandbox(FakeClient(files=files))

    sb.write_file("/mnt/user-data/outputs/report.bin", " tail", append=True)

    assert files.read_calls == [("/home/user/outputs/report.bin", "bytes")]
    assert files.write_calls == [("/home/user/outputs/report.bin", original + b" tail")]


def test_append_binary_preimage_through_real_filesystem(monkeypatch):
    # Put the double below the SDK: drive the real E2B Filesystem over an
    # in-memory transport so a change in the SDK's GET decoding or multipart
    # encoding fails here, not only in production. The fake client above pins
    # the adapter's arguments; this pins the bytes that reach the wire.
    import inspect

    import httpx
    from e2b.connection_config import ConnectionConfig
    from e2b.sandbox_sync.filesystem.filesystem import Filesystem
    from packaging.version import Version

    original = b"binary\xff\xfepayload"
    # A non-ASCII tail also pins the UTF-8 encoding of the appended chunk.
    tail = " é"
    uploads: list[tuple[httpx.Request, bytes]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/files"
        if request.method == "GET":
            assert request.url.params["path"] == "/home/user/outputs/report.bin"
            return httpx.Response(200, content=original)
        assert request.method == "POST", request.method
        uploads.append((request, request.read()))
        return httpx.Response(
            200,
            json=[{"name": "report.bin", "type": "file", "path": "/home/user/outputs/report.bin"}],
        )

    config = ConnectionConfig(api_key="test", domain="e2b.app", validate_api_key=False)
    # e2b >= 2.64 takes one envd client in the constructor and reads through a
    # second one it builds itself; earlier releases create the client lazily.
    takes_envd_api = "envd_api" in inspect.signature(Filesystem.__init__).parameters
    with httpx.Client(base_url="https://sandbox.invalid", transport=httpx.MockTransport(handle)) as http:
        if takes_envd_api:
            files = Filesystem("https://sandbox.invalid", Version("0.6.2"), config, http)
            files._envd_api_download = http
        else:
            files = Filesystem("https://sandbox.invalid", Version("0.6.2"), config)
            monkeypatch.setattr(files, "_create_envd_api", lambda: http)
        sb = _make_sandbox(FakeClient(files=files))  # type: ignore[arg-type]

        sb.write_file("/mnt/user-data/outputs/report.bin", tail, append=True)

    assert len(uploads) == 1
    request, body = uploads[0]
    assert request.url.params["path"] == "/home/user/outputs/report.bin"
    assert request.headers["content-type"].startswith("multipart/form-data")
    assert b'filename="/home/user/outputs/report.bin"' in body
    assert original + tail.encode("utf-8") in body
    assert b"\xef\xbf\xbd" not in body


def test_read_file_raises_on_non_utf8_bytes():
    # read_file used to fetch the text format (httpx r.text, errors="replace")
    # and hand U+FFFD to the model as a successful read; str_replace then wrote
    # it back. Both the full and the ranged read must request bytes and raise.
    files = FakeFilesAPI(store={"/home/user/outputs/report.bin": b"binary\xff\xfepayload"})
    sb = _make_sandbox(FakeClient(files=files))

    for kwargs in ({}, {"start_line": 1, "end_line": 1}):
        with pytest.raises(UnicodeDecodeError):
            sb.read_file("/mnt/user-data/outputs/report.bin", **kwargs)

    assert all(call == ("/home/user/outputs/report.bin", "bytes") for call in files.read_calls)


def test_read_file_non_utf8_through_real_filesystem(monkeypatch):
    # Put the double below the SDK, as the append pre-image test above does:
    # the real Filesystem must return raw bytes for format="bytes", and the
    # adapter must reject them instead of decoding with U+FFFD.
    import inspect

    import httpx
    from e2b.connection_config import ConnectionConfig
    from e2b.sandbox_sync.filesystem.filesystem import Filesystem
    from packaging.version import Version

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.params["path"] == "/home/user/workspace/report.bin"
        return httpx.Response(200, content=b"binary\xff\xfepayload")

    config = ConnectionConfig(api_key="test", domain="e2b.app", validate_api_key=False)
    takes_envd_api = "envd_api" in inspect.signature(Filesystem.__init__).parameters
    with httpx.Client(base_url="https://sandbox.invalid", transport=httpx.MockTransport(handle)) as http:
        if takes_envd_api:
            files = Filesystem("https://sandbox.invalid", Version("0.6.2"), config, http)
            files._envd_api_download = http
        else:
            files = Filesystem("https://sandbox.invalid", Version("0.6.2"), config)
            monkeypatch.setattr(files, "_create_envd_api", lambda: http)
        with pytest.raises(UnicodeDecodeError):
            _make_sandbox(FakeClient(files=files)).read_file("/mnt/user-data/workspace/report.bin")  # type: ignore[arg-type]


# ── Remote grep/glob failure contract against a real POSIX sh (#5376) ─────────


_RS_NON_LF_SEPARATORS = [
    pytest.param("\r", id="carriage-return"),
    pytest.param("\v", id="vertical-tab"),
    pytest.param("\f", id="form-feed"),
    pytest.param("\x1c", id="file-separator"),
    pytest.param("\x1d", id="group-separator"),
    pytest.param("\x1e", id="record-separator"),
    pytest.param("\x85", id="next-line"),
    pytest.param("\u2028", id="line-separator"),
    pytest.param("\u2029", id="paragraph-separator"),
]


class _RsShellCommands:
    """``client.commands`` that runs each command string in a real local ``sh``."""

    def __init__(self, env: dict[str, str]) -> None:
        self.calls: list[str] = []
        self._env = env

    def run(self, cmd: str, envs: dict[str, str] | None = None, **kwargs) -> SimpleNamespace:
        self.calls.append(cmd)
        # ``sh -c`` (not ``-lc``) keeps a login profile from overriding the fake PATH.
        # Decode bytes ourselves so text-mode universal newlines cannot alter CR in paths/content.
        proc = subprocess.run(["sh", "-c", cmd], capture_output=True, env=self._env, check=False)
        return SimpleNamespace(stdout=proc.stdout.decode("utf-8"), stderr=proc.stderr.decode("utf-8"), exit_code=proc.returncode)


def _rs_sandbox(tmp_path, failing: str | None = None):
    return _make_sandbox(FakeClient(commands=_RsShellCommands(remote_search_env(tmp_path, failing))))


@requires_search_tools
@pytest.mark.parametrize("relative_path", ["plain.txt", "report:2026.txt", "report:2:2026.txt", "2026-10-09T13:45:00.txt", "reports:2026/result.txt"])
@pytest.mark.parametrize("search_scope", ["directory", "single_file", "filtered_directory"])
def test_remote_grep_preserves_colons_in_paths(tmp_path, relative_path, search_scope):
    target = tmp_path / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("header\nneedle: hello:world\n", encoding="utf-8")
    root = target if search_scope == "single_file" else tmp_path
    glob = "*.txt" if search_scope == "filtered_directory" else None

    matches, truncated = _rs_sandbox(tmp_path).grep(str(root), "needle", glob=glob)

    assert [(match.path, match.line_number, match.line) for match in matches] == [(str(target), 2, "needle: hello:world")]
    assert truncated is False


@requires_search_tools
@pytest.mark.parametrize("separator", _RS_NON_LF_SEPARATORS)
@pytest.mark.parametrize("path_template", ["report{}2026.txt", "reports{}2026/result.txt"], ids=["filename", "parent-directory"])
@pytest.mark.parametrize("search_scope", ["directory", "single_file", "filtered_directory"])
def test_remote_grep_preserves_non_lf_separators_in_paths(tmp_path, separator, path_template, search_scope):
    target = tmp_path / path_template.format(separator)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("header\nneedle: hello:world\n", encoding="utf-8")
    root = target if search_scope == "single_file" else tmp_path
    glob = "*.txt" if search_scope == "filtered_directory" else None

    matches, truncated = _rs_sandbox(tmp_path).grep(str(root), "needle", glob=glob)

    assert [(match.path, match.line_number, match.line) for match in matches] == [(str(target), 2, "needle: hello:world")]
    assert truncated is False


@requires_search_tools
@pytest.mark.parametrize("separator", _RS_NON_LF_SEPARATORS)
def test_remote_grep_preserves_non_lf_separators_in_content(tmp_path, separator):
    target = tmp_path / "plain.txt"
    line = f"needle: before{separator}after"
    target.write_bytes(f"header\n{line}\n".encode())

    matches, truncated = _rs_sandbox(tmp_path).grep(str(tmp_path), "needle")

    assert [(match.path, match.line_number, match.line) for match in matches] == [(str(target), 2, line)]
    assert truncated is False


@requires_search_tools
@pytest.mark.parametrize("separator", _RS_NON_LF_SEPARATORS)
@pytest.mark.parametrize("path_template", ["report{}2026.txt", "reports{}2026/result.txt"], ids=["filename", "parent-directory"])
def test_remote_glob_preserves_non_lf_separators_in_paths(tmp_path, separator, path_template):
    target = tmp_path / path_template.format(separator)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("content\n", encoding="utf-8")

    matches, truncated = _rs_sandbox(tmp_path).glob(str(tmp_path), "*.txt")

    assert matches == [str(target)]
    assert truncated is False


class TestRemoteSearch(RemoteSearchContract):
    @staticmethod
    def make_sandbox(tmp_path, monkeypatch, failing=None):
        return _rs_sandbox(tmp_path, failing)


@requires_search_tools
@pytest.mark.parametrize(("entries", "truncated"), [(50, False), (51, True)])
def test_remote_grep_reports_single_file_overflow(tmp_path, entries, truncated) -> None:
    # The shell command must retain one more match per file than the caller's
    # cap. Otherwise 51 matches in this single file look complete at a cap of
    # 50 because the raw-output cap is not reached.
    source = tmp_path / "src.py"
    source.write_text("needle\n" * entries, encoding="utf-8")

    matches, reported = _rs_sandbox(tmp_path).grep(str(tmp_path), "needle", max_results=50)

    assert len(matches) == 50
    assert reported is truncated


@pytest.mark.parametrize("op", ["grep", "glob"])
def test_remote_search_raises_when_the_client_call_fails(op):
    sb = _make_sandbox(FakeClient(commands=FakeCommandsAPI([FakeCommandsAPI.GONE])))
    with pytest.raises(OSError):
        run_search(sb, op, "/mnt/user-data/workspace")


def _signal_lifecycle_wait(monkeypatch, provider, worker_name, reached):
    """Observe the competing operation at its blocked lock or SDK callback.

    The SDK callback signals on the unfixed implementation; the lock signals
    after serialization is added. This forces both interleavings without sleeps.
    """
    lifecycle = provider._sandbox_lifecycle

    @contextmanager
    def observed(sandbox_id, **kwargs):
        if threading.current_thread().name == worker_name:
            with provider._lock:
                entry = provider._lifecycle_locks.get((kwargs.get("domain", "ownership"), sandbox_id))
                if entry is not None:
                    if entry[0].acquire(blocking=False):
                        entry[0].release()
                    else:
                        reached.set()
        with lifecycle(sandbox_id, **kwargs):
            yield

    monkeypatch.setattr(provider, "_sandbox_lifecycle", observed)


@pytest.mark.parametrize("thread_bound", [True, False])
def test_reconcile_renewal_cannot_overwrite_concurrent_release(monkeypatch, thread_bound):
    provider = _make_provider(idle_timeout=30)
    vm = _ReconciliationClock(30)
    _bind_clock(monkeypatch, vm)
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.connect_factory = vm.connect
    client = FakeClient(sandbox_id="sb-race")
    provider._sandboxes["sb-race"] = _make_sandbox(client)
    if thread_bound:
        provider._thread_sandboxes[provider._thread_key("t1", "u1")] = "sb-race"
    monkeypatch.setattr(provider, "_sync_outputs_to_host", lambda *args, **kwargs: None)
    monkeypatch.setattr(provider, "_list_remote_entries", lambda _metadata: ([_info("sb-race", "u1", "t1")] if vm.now < vm.expiry else [], False, True))
    renewal_started, finish_renewal, release_reached = threading.Event(), threading.Event(), threading.Event()
    writes = []

    def set_timeout(seconds):
        if seconds > 30:
            renewal_started.set()
            assert finish_renewal.wait(5)
        vm.set_timeout(seconds)
        writes.append(seconds)
        if seconds == 30:
            release_reached.set()

    monkeypatch.setattr(client, "set_timeout", set_timeout)
    _signal_lifecycle_wait(monkeypatch, provider, "release-race", release_reached)

    def release():
        threading.current_thread().name = "release-race"
        provider.release("sb-race")

    with ThreadPoolExecutor(max_workers=2) as executor:
        renewing = executor.submit(provider._reconcile_remote_sandboxes)
        try:
            assert renewal_started.wait(5)
            # One blocked VM must not hold the provider-wide state lock or
            # prevent a different VM's lifecycle operation from completing.
            executor.submit(provider.release, "sb-unrelated").result(timeout=5)
            releasing = executor.submit(release)
            assert release_reached.wait(5)
        finally:
            finish_renewal.set()
        renewing.result(timeout=5)
        releasing.result(timeout=5)

    assert writes[-1] == 30, writes
    vm.now = 31
    stats = provider._reconcile_remote_sandboxes()
    assert stats.adopted == 0
    assert "sb-race" not in provider._sandboxes
    assert "sb-race" not in provider._warm_pool


def test_reconcile_discards_active_snapshot_after_release(monkeypatch):
    provider = _make_provider(idle_timeout=30)
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.list_return = [_info("sb-race", "u1", "t1")]
    client = FakeClient(sandbox_id="sb-race")
    provider._sandboxes["sb-race"] = _make_sandbox(client)
    provider._thread_sandboxes[provider._thread_key("t1", "u1")] = "sb-race"
    monkeypatch.setattr(provider, "_sync_outputs_to_host", lambda *args, **kwargs: None)
    snapshot_taken, continue_renewal = threading.Event(), threading.Event()
    lifecycle = provider._sandbox_lifecycle

    @contextmanager
    def pause_before_lock(sandbox_id, **kwargs):
        if threading.current_thread().name == "stale-active":
            snapshot_taken.set()
            assert continue_renewal.wait(5)
        with lifecycle(sandbox_id, **kwargs):
            yield

    monkeypatch.setattr(provider, "_sandbox_lifecycle", pause_before_lock)

    def reconcile():
        threading.current_thread().name = "stale-active"
        return provider._reconcile_remote_sandboxes()

    with ThreadPoolExecutor(max_workers=1) as executor:
        renewing = executor.submit(reconcile)
        try:
            assert snapshot_taken.wait(5)
            provider.release("sb-race")
        finally:
            continue_renewal.set()
        assert renewing.result(timeout=5).adopted == 0

    assert client.timeouts_set == [30]
    assert "sb-race" in provider._warm_pool
    assert "sb-race" not in provider._sandboxes


@pytest.mark.parametrize("reparked_at", [601, 0])
def test_warm_sweep_rechecks_entry_after_reclaim_and_release(monkeypatch, reparked_at):
    provider = _make_provider(idle_timeout=30)
    vm = _ReconciliationClock(1190)
    vm.now = 601
    _bind_clock(monkeypatch, vm)
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.connect_factory = vm.connect
    seed = provider._stable_seed("t1", "u1")
    provider._warm_pool["sb-race"] = (seed, 0)
    provider._ownership.take("sb-race")
    provider._owned_sandbox_ids.add("sb-race")
    monkeypatch.setattr(provider, "_sync_outputs_to_host", lambda *args, **kwargs: None)
    snapshot_taken, continue_cleanup = threading.Event(), threading.Event()
    lifecycle = provider._sandbox_lifecycle

    @contextmanager
    def pause_before_lock(sandbox_id, **kwargs):
        if threading.current_thread().name == "stale-warm":
            snapshot_taken.set()
            assert continue_cleanup.wait(5)
        with lifecycle(sandbox_id, **kwargs):
            yield

    monkeypatch.setattr(provider, "_sandbox_lifecycle", pause_before_lock)

    def sweep():
        threading.current_thread().name = "stale-warm"
        provider._sweep_expired_warm_entries()

    with ThreadPoolExecutor(max_workers=1) as executor:
        sweeping = executor.submit(sweep)
        try:
            assert snapshot_taken.wait(5)
            assert provider.acquire("t1", user_id="u1") == "sb-race"
            # A clock adjustment can give the new entry the old timestamp.
            vm.now = reparked_at
            provider.release("sb-race")
        finally:
            continue_cleanup.set()
        sweeping.result(timeout=5)

    assert provider._warm_pool["sb-race"] == (seed, reparked_at)
    assert provider._ownership.owner("sb-race") == provider._owner_id
    assert "sb-race" in provider._owned_sandbox_ids


def test_warm_sweep_cannot_delete_concurrent_discovery_lease(monkeypatch):
    provider = _make_provider(idle_timeout=30)
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.list_return = [_info("sb-race", "u1", "t1")]
    provider._warm_pool["sb-race"] = (provider._stable_seed("t1", "u1"), time.monotonic() - 31)
    provider._ownership.take("sb-race")
    provider._owned_sandbox_ids.add("sb-race")
    cleanup_started, finish_cleanup, acquire_reached = threading.Event(), threading.Event(), threading.Event()
    release_ownership = provider._release_ownership

    def delayed_cleanup(sid):
        cleanup_started.set()
        assert finish_cleanup.wait(5)
        release_ownership(sid)

    monkeypatch.setattr(provider, "_release_ownership", delayed_cleanup)
    take = provider._ownership.take

    def observe_take(sid):
        result = take(sid)
        acquire_reached.set()
        return result

    monkeypatch.setattr(provider._ownership, "take", observe_take)
    _signal_lifecycle_wait(monkeypatch, provider, "discovery-race", acquire_reached)

    def discover():
        threading.current_thread().name = "discovery-race"
        return provider._discover_remote_sandbox("t1", user_id="u1")

    with ThreadPoolExecutor(max_workers=2) as executor:
        sweeping = executor.submit(provider._sweep_expired_warm_entries)
        try:
            assert cleanup_started.wait(5)
            discovering = executor.submit(discover)
            assert acquire_reached.wait(5)
        finally:
            finish_cleanup.set()
        sweeping.result(timeout=5)
        assert discovering.result(timeout=5) == "sb-race"

    assert "sb-race" in provider._sandboxes
    assert provider._ownership.owner("sb-race") == provider._owner_id
    assert "sb-race" in provider._owned_sandbox_ids
    provider._refresh_owned_leases()
    assert provider._ownership.owner("sb-race") == provider._owner_id


def test_warm_sweep_serializes_with_lapsed_lease_renewal(monkeypatch):
    provider = _make_provider(idle_timeout=30)
    provider._warm_pool["sb-race"] = (provider._stable_seed("t1", "u1"), time.monotonic() - 31)
    provider._owned_sandbox_ids.add("sb-race")
    renewal_started, finish_renewal, cleanup_reached = threading.Event(), threading.Event(), threading.Event()
    renew = provider._ownership.renew

    def delayed_renew(sid):
        outcome = renew(sid)
        renewal_started.set()
        assert finish_renewal.wait(5)
        return outcome

    monkeypatch.setattr(provider._ownership, "renew", delayed_renew)
    release_ownership = provider._release_ownership

    def observed_release(sid):
        release_ownership(sid)
        cleanup_reached.set()

    monkeypatch.setattr(provider, "_release_ownership", observed_release)
    _signal_lifecycle_wait(monkeypatch, provider, "warm-cleanup-race", cleanup_reached)

    def sweep():
        threading.current_thread().name = "warm-cleanup-race"
        provider._sweep_expired_warm_entries()

    with ThreadPoolExecutor(max_workers=2) as executor:
        renewing = executor.submit(provider._refresh_owned_leases)
        try:
            assert renewal_started.wait(5)
            sweeping = executor.submit(sweep)
            assert cleanup_reached.wait(5)
        finally:
            finish_renewal.set()
        renewing.result(timeout=5)
        sweeping.result(timeout=5)

    assert provider._ownership.owner("sb-race") is None
    assert "sb-race" not in provider._owned_sandbox_ids
    assert "sb-race" not in provider._warm_pool


def test_release_output_sync_does_not_block_ownership_heartbeat(monkeypatch):
    provider = _make_provider(idle_timeout=30)
    client = FakeClient(sandbox_id="sb-race")
    provider._sandboxes["sb-race"] = _make_sandbox(client)
    provider._thread_sandboxes[provider._thread_key("t1", "u1")] = "sb-race"
    provider._ownership.take("sb-race")
    provider._owned_sandbox_ids.add("sb-race")
    syncing, finish_sync, renewal_reached = threading.Event(), threading.Event(), threading.Event()
    renewed = threading.Event()

    def sync(*args, **kwargs):
        syncing.set()
        assert finish_sync.wait(5)

    monkeypatch.setattr(provider, "_sync_outputs_to_host", sync)
    renew = provider._ownership.renew

    def observed_renew(sid):
        result = renew(sid)
        renewed.set()
        renewal_reached.set()
        return result

    monkeypatch.setattr(provider._ownership, "renew", observed_renew)
    _signal_lifecycle_wait(monkeypatch, provider, "release-heartbeat", renewal_reached)

    def heartbeat():
        threading.current_thread().name = "release-heartbeat"
        provider._refresh_owned_leases()

    with ThreadPoolExecutor(max_workers=2) as executor:
        releasing = executor.submit(provider.release, "sb-race")
        try:
            assert syncing.wait(5)
            renewing = executor.submit(heartbeat)
            assert renewal_reached.wait(5)
            renewed_during_sync = renewed.is_set()
        finally:
            finish_sync.set()
        releasing.result(timeout=5)
        renewing.result(timeout=5)

    assert renewed_during_sync, "output sync must not starve the ownership heartbeat"


def test_reconcile_does_not_readopt_a_release_in_progress(monkeypatch):
    provider = _make_provider(idle_timeout=30)
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.list_return = [_info("sb-race", "u1", "t1")]
    client = FakeClient(sandbox_id="sb-race")
    provider._sandboxes["sb-race"] = _make_sandbox(client)
    provider._thread_sandboxes[provider._thread_key("t1", "u1")] = "sb-race"
    provider._ownership.take("sb-race")
    provider._owned_sandbox_ids.add("sb-race")
    syncing, finish_sync = threading.Event(), threading.Event()

    def sync(*args, **kwargs):
        syncing.set()
        assert finish_sync.wait(5)

    monkeypatch.setattr(provider, "_sync_outputs_to_host", sync)
    with ThreadPoolExecutor(max_workers=1) as executor:
        releasing = executor.submit(provider.release, "sb-race")
        try:
            assert syncing.wait(5)
            stats = provider._reconcile_remote_sandboxes()
        finally:
            finish_sync.set()
        releasing.result(timeout=5)

    assert stats.adopted == 0
    assert sdk.connect_calls == []
    assert "sb-race" not in provider._sandboxes
    assert "sb-race" in provider._warm_pool
    assert "sb-race" not in provider._remote_ops_in_progress


@pytest.mark.parametrize("inventory_complete", [False, True])
def test_warm_sweep_leaves_shared_capacity_to_inventory(monkeypatch, inventory_complete):
    provider = _make_provider(idle_timeout=30)
    store = _install_shared_deployment_capacity(provider)
    provider._warm_pool["sb-old"] = (provider._stable_seed("t1", "u1"), time.monotonic() - 31)
    monkeypatch.setattr(provider, "_list_remote_entries", lambda _metadata: ([], False, inventory_complete))

    provider._reconcile_remote_sandboxes()

    assert "sb-old" not in provider._warm_pool
    store.release.assert_not_called()
    assert store.reconcile.call_args.kwargs["complete"] is inventory_complete
    assert store.reconcile.call_args.kwargs["remote_sandboxes"] == {}


def test_active_keepalive_does_not_change_warm_idle_timeout(monkeypatch):
    provider = _make_provider(idle_timeout=30)
    sdk = _install_fake_sdk(monkeypatch, provider)
    client = FakeClient(sandbox_id="sb-active")
    provider._sandboxes["sb-active"] = _make_sandbox(client)
    provider._thread_sandboxes[provider._thread_key("t1", "u1")] = "sb-active"
    sdk.list_return = [_info("sb-active", "u1", "t1")]
    monkeypatch.setattr(provider, "_sync_outputs_to_host", lambda *args, **kwargs: None)

    provider._reconcile_remote_sandboxes()
    assert client.timeouts_set[-1] > provider._config["reconciliation_interval_seconds"]
    provider.release("sb-active")
    assert client.timeouts_set[-1] == 30
    before = list(client.timeouts_set)
    provider._reconcile_remote_sandboxes()
    assert client.timeouts_set == before
    assert sdk.connect_calls == []


@pytest.mark.parametrize("thread_id", ["t1", None])
def test_release_owns_final_timeout_after_inflight_active_renewal(monkeypatch, thread_id):
    provider = _make_provider(idle_timeout=30)
    _install_fake_sdk(monkeypatch, provider)
    client = FakeClient(sandbox_id="sb-race")
    provider._sandboxes["sb-race"] = _make_sandbox(client, sandbox_id="sb-race")
    unrelated = FakeClient(sandbox_id="sb-other")
    provider._sandboxes["sb-other"] = _make_sandbox(unrelated, sandbox_id="sb-other")
    if thread_id:
        provider._thread_sandboxes[provider._thread_key(thread_id, "u1")] = "sb-race"
    monkeypatch.setattr(provider, "_sync_outputs_to_host", lambda *args, **kwargs: None)
    renewing = threading.Event()
    finish_renewal = threading.Event()
    release_started = threading.Event()
    idle_written = threading.Event()

    def set_timeout(seconds):
        if seconds > 30:
            renewing.set()
            assert finish_renewal.wait(5)
        else:
            idle_written.set()
        client.timeouts_set.append(seconds)

    def release():
        release_started.set()
        provider.release("sb-race")

    monkeypatch.setattr(client, "set_timeout", set_timeout)
    with ThreadPoolExecutor(max_workers=2) as pool:
        renewal = pool.submit(provider._reconcile_remote_sandboxes)
        try:
            assert renewing.wait(5)
            provider.release("sb-other")
            assert unrelated.timeouts_set == [30]
            released = pool.submit(release)
            assert release_started.wait(5)
            # A warm timeout cannot be sent while an older active write is
            # still in flight. The bounded wait gives the contender a turn.
            wrote_idle_early = idle_written.wait(0.1)
        finally:
            finish_renewal.set()
        renewal.result(timeout=5)
        released.result(timeout=5)

    assert not wrote_idle_early
    assert client.timeouts_set == [300, 30]
    assert "sb-race" in provider._warm_pool
    assert "sb-race" not in provider._sandboxes
    assert unrelated.timeouts_set == [30], "a stale active snapshot must not renew a released client"
    assert provider._lifecycle_locks == {}


@pytest.mark.parametrize("acquire_path", ["discover", "claim"])
def test_warm_sweep_cannot_release_reacquired_ownership(monkeypatch, acquire_path):
    provider = _make_provider(idle_timeout=30)
    sdk = _install_fake_sdk(monkeypatch, provider)
    sdk.list_return = [_info("sb-race", "u1", "t1")]
    provider._warm_pool["sb-race"] = (provider._stable_seed("t1", "u1"), time.monotonic() - 31)
    provider._owned_sandbox_ids.add("sb-race")
    provider._ownership.take("sb-race")
    cleaning = threading.Event()
    finish_cleanup = threading.Event()
    acquiring = threading.Event()
    acquired = threading.Event()
    original_release = provider._ownership.release

    def delayed_release(sandbox_id):
        cleaning.set()
        assert finish_cleanup.wait(5)
        original_release(sandbox_id)

    def acquire():
        acquiring.set()
        if acquire_path == "discover":
            result = provider._discover_remote_sandbox("t1", user_id="u1")
        else:
            result = provider._claim_ownership("sb-race")
        acquired.set()
        return result

    monkeypatch.setattr(provider._ownership, "release", delayed_release)
    with ThreadPoolExecutor(max_workers=2) as pool:
        sweep = pool.submit(provider._sweep_expired_warm_entries)
        try:
            assert cleaning.wait(5)
            acquisition = pool.submit(acquire)
            assert acquiring.wait(5)
            acquired_before_cleanup = acquired.wait(0.1)
        finally:
            finish_cleanup.set()
        sweep.result(timeout=5)
        result = acquisition.result(timeout=5)

    assert not acquired_before_cleanup
    assert provider._ownership.owner("sb-race") == provider._owner_id
    assert "sb-race" in provider._owned_sandbox_ids
    if acquire_path == "discover":
        assert result == "sb-race"
        assert "sb-race" in provider._sandboxes
    else:
        assert result is True
    assert provider._lifecycle_locks == {}


@pytest.mark.parametrize("transition", ["repark", "acquire"])
def test_warm_sweep_rechecks_snapshot_after_lifecycle_wait(monkeypatch, transition):
    provider = _make_provider(idle_timeout=30)
    sid = "sb-stale-snapshot"
    old_entry = (provider._stable_seed("t1", "u1"), time.monotonic() - 31)
    provider._warm_pool[sid] = old_entry
    provider._owned_sandbox_ids.add(sid)
    provider._ownership.take(sid)
    mount_result = MagicMock()
    provider._mount_results[sid] = mount_result
    lifecycle = provider._sandbox_lifecycle
    first = True

    @contextmanager
    def transition_before_lock(sandbox_id):
        nonlocal first
        if first:
            first = False
            # The sweep has already captured old_entry. A competing operation
            # completes before it acquires the lifecycle lock.
            if transition == "repark":
                provider._warm_pool[sid] = (old_entry[0], time.monotonic())
            else:
                provider._publish_ownership(sid)
        with lifecycle(sandbox_id):
            yield

    monkeypatch.setattr(provider, "_sandbox_lifecycle", transition_before_lock)
    provider._sweep_expired_warm_entries()

    assert sid in provider._warm_pool
    assert sid in provider._owned_sandbox_ids
    assert provider._ownership.owner(sid) == provider._owner_id
    assert provider._mount_results[sid] is mount_result
    assert provider._lifecycle_locks == {}


def test_lifecycle_lock_is_reclaimed_after_nested_failure():
    provider = _make_provider()
    with pytest.raises(RuntimeError, match="remote failure"):
        with provider._sandbox_lifecycle("sb-failed"):
            with provider._sandbox_lifecycle("sb-failed"):
                raise RuntimeError("remote failure")
    assert provider._lifecycle_locks == {}


def test_cleanup_lifecycle_remains_available_after_acquire_shutdown(monkeypatch):
    provider = _make_provider()
    _install_fake_sdk(monkeypatch, provider)
    client = FakeClient(sandbox_id="sb-shutdown")
    provider._sandboxes["sb-shutdown"] = _make_sandbox(client)
    provider._publish_ownership("sb-shutdown")

    provider.shutdown()
    provider.release("sb-shutdown")

    assert client.killed
    assert provider._ownership.owner("sb-shutdown") is None
    assert provider._lifecycle_locks == {}


def test_slow_active_timeout_does_not_expire_ownership(monkeypatch):
    from deerflow.sandbox.ownership.memory import MemoryOwnershipStore

    provider = _make_provider()
    _install_fake_sdk(monkeypatch, provider)
    now = [0.0]
    owner = MemoryOwnershipStore(owner_id=provider._owner_id, ttl_seconds=40, time_source=lambda: now[0])
    peer = MemoryOwnershipStore(owner_id="peer", ttl_seconds=40, time_source=lambda: now[0])
    # Exercise real expiry and peer claims against one shared lease table.
    peer._leases = owner._leases
    peer._lock = owner._lock
    provider._ownership = owner
    provider._ownership_config.renewal_interval_seconds = 10
    for sid in ("sb-slow", "sb-other"):
        client = FakeClient(sandbox_id=sid)
        provider._sandboxes[sid] = _make_sandbox(client, sandbox_id=sid)
        provider._publish_ownership(sid)
    writing, finish_write = threading.Event(), threading.Event()

    def slow_timeout(seconds):
        writing.set()
        assert finish_write.wait(5)

    monkeypatch.setattr(provider._sandboxes["sb-slow"].client, "set_timeout", slow_timeout)
    now[0] = 10.0
    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(provider._reconcile_remote_sandboxes)
        try:
            assert writing.wait(5)
            # Renewal must finish before the control-plane request returns,
            # for both this VM and the rest of the ownership renewal pass.
            pool.submit(provider._refresh_owned_leases).result(timeout=1)
            now[0] = 41.0
            for sid in ("sb-slow", "sb-other"):
                assert owner.owner(sid) == provider._owner_id
                assert not peer.claim(sid, for_destroy=True)
        finally:
            finish_write.set()
        writer.result(timeout=5)
    assert provider._lifecycle_locks == {}


def test_warm_sweep_cannot_race_lapsed_lease_reclaim(monkeypatch):
    from deerflow.sandbox.ownership import RenewOutcome

    provider = _make_provider(idle_timeout=30)
    sid = "sb-lapsed"
    provider._warm_pool[sid] = (provider._stable_seed("t1", "u1"), time.monotonic() - 31)
    provider._owned_sandbox_ids.add(sid)
    renewing = threading.Event()
    finish_renewal = threading.Event()
    sweep_started = threading.Event()
    swept = threading.Event()

    def renew(_sandbox_id):
        renewing.set()
        assert finish_renewal.wait(5)
        return RenewOutcome.LAPSED

    def sweep():
        sweep_started.set()
        provider._sweep_expired_warm_entries()
        swept.set()

    monkeypatch.setattr(provider._ownership, "renew", renew)
    with ThreadPoolExecutor(max_workers=2) as pool:
        renewal = pool.submit(provider._refresh_owned_leases)
        try:
            assert renewing.wait(5)
            cleanup = pool.submit(sweep)
            assert sweep_started.wait(5)
            swept_before_renewal = swept.wait(0.1)
        finally:
            finish_renewal.set()
        renewal.result(timeout=5)
        cleanup.result(timeout=5)

    assert not swept_before_renewal
    assert provider._ownership.owner(sid) is None
    assert sid not in provider._owned_sandbox_ids
    assert provider._lifecycle_locks == {}
