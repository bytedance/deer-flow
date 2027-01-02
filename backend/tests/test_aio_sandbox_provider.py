"""Tests for AioSandboxProvider mount helpers."""

import asyncio
import contextlib
import hashlib
import importlib
import json
import logging
import os
import stat
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import httpx
import pytest
from _windows_acl_helpers import _windows_acl_owner_sid, _windows_acl_sids
from pydantic import ValidationError

from deerflow.config.paths import Paths, SkillSandboxScope, join_host_path
from deerflow.config.sandbox_config import SandboxConfig
from deerflow.runtime.user_context import reset_current_user, set_current_user
from deerflow.sandbox.acquire_serialization import AcquireSerializer
from deerflow.sandbox.exceptions import SandboxRecoveryDeferredError
from deerflow.sandbox.recovery import SandboxFailureEvidence, SandboxInstanceRef

_LEGACY_COLLIDING_IDENTITIES = (
    ("user-9721", "thread-9721"),
    ("user-94361", "thread-94361"),
)

# ── thread-data mount configuration ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("sandbox_overrides", "expected"),
    [
        ({}, None),
        ({"thread_data_mounts": True}, True),
        ({"thread_data_mounts": False}, False),
    ],
)
def test_load_config_preserves_thread_data_mounts_override(sandbox_overrides, expected, monkeypatch):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    sandbox_config = SandboxConfig(
        use="deerflow.community.aio_sandbox:AioSandboxProvider",
        **sandbox_overrides,
    )
    app_config = SimpleNamespace(sandbox=sandbox_config, stream_bridge=None)
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)

    loaded = provider._load_config()

    assert loaded["thread_data_mounts"] is expected
    assert loaded["skills_container_path"] == "/mnt/skills"
    assert loaded["max_shell_sessions"] is None
    assert "MAX_SHELL_SESSIONS" not in loaded["environment"]


def test_load_config_snapshots_custom_skills_container_path(monkeypatch):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    sandbox_config = SandboxConfig(
        use="deerflow.community.aio_sandbox:AioSandboxProvider",
    )
    app_config = SimpleNamespace(
        sandbox=sandbox_config,
        stream_bridge=None,
        skills=SimpleNamespace(container_path="/custom-skills"),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)

    assert provider._load_config()["skills_container_path"] == "/custom-skills"


def test_load_config_wires_bash_command_timeout_to_aio_default(monkeypatch):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    sandbox_config = SandboxConfig(
        use="deerflow.community.aio_sandbox:AioSandboxProvider",
        bash_command_timeout=42.5,
    )
    app_config = SimpleNamespace(sandbox=sandbox_config, stream_bridge=None)
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)

    assert provider._load_config()["command_timeout"] == 42.5


@pytest.mark.parametrize("invalid_timeout", [float("nan"), float("inf"), float("-inf"), 0, -1])
def test_positive_float_rejects_non_positive_or_non_finite_values(invalid_timeout):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")

    with pytest.raises(ValueError, match="sandbox.bash_command_timeout must be positive"):
        aio_mod.AioSandboxProvider._positive_float("bash_command_timeout", invalid_timeout, 600)


def test_positive_float_accepts_fractional_value():
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")

    assert aio_mod.AioSandboxProvider._positive_float("bash_command_timeout", 42.5, 600) == 42.5


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_bash_command_timeout_rejects_non_finite_values(value):
    with pytest.raises(ValidationError):
        SandboxConfig(bash_command_timeout=value)


@pytest.mark.parametrize("bash_capacity", [1, 50])
def test_register_created_sandbox_forwards_configured_command_timeout(tmp_path, bash_capacity):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config["command_timeout"] = 42
    provider._config["max_bash_sessions"] = bash_capacity
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._publish_ownership = MagicMock()
    info = aio_mod.SandboxInfo(sandbox_id="sandbox-timeout", sandbox_url="http://sandbox")

    with patch.object(aio_mod, "AioSandbox") as sandbox_cls:
        provider._register_created_sandbox("thread-timeout", "sandbox-timeout", info, user_id="user-timeout")

    sandbox_cls.assert_called_once_with(
        id="sandbox-timeout",
        base_url="http://sandbox",
        request_headers=info.request_headers,
        default_command_timeout=42,
        max_bash_sessions=bash_capacity,
        lark_cli_broker=False,
        on_failure=provider._on_client_failure,
    )


def test_load_config_sizes_aio_shell_capacity_for_subagent_runtime(monkeypatch):
    """Twelve subagents must not exceed AIO 1.11's ten-session default."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    sandbox_config = SandboxConfig(
        use="deerflow.community.aio_sandbox:AioSandboxProvider",
    )
    app_config = SimpleNamespace(
        sandbox=sandbox_config,
        stream_bridge=None,
        subagent_runtime=SimpleNamespace(max_running=12),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)

    loaded = provider._load_config()

    assert loaded["max_shell_sessions"] == 13
    assert loaded["environment"]["MAX_SHELL_SESSIONS"] == str(loaded["max_shell_sessions"])


@pytest.mark.parametrize("remote", [False, True], ids=["docker", "provisioner"])
@pytest.mark.parametrize("persisted_capacity", [4, 9, 13])
def test_backend_checks_runtime_minimum_without_overriding_image_default(monkeypatch, remote, persisted_capacity):
    """Removing a four-session override must not reuse it for eight subagents."""
    from deerflow.community.aio_sandbox import aio_sandbox_provider as aio_mod
    from deerflow.community.aio_sandbox import local_backend as local_mod
    from deerflow.community.aio_sandbox import remote_backend as remote_mod

    app_config = SimpleNamespace(
        sandbox=SandboxConfig(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            container_prefix="sandbox",
            provisioner_url="http://provisioner:8002" if remote else None,
            environment={"MAX_SHELL_SESSIONS": "4"},
        ),
        stream_bridge=None,
        subagent_runtime=SimpleNamespace(max_running=3),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
    assert provider._load_config()["max_shell_sessions"] == 4
    app_config.subagent_runtime.max_running = 8
    app_config.sandbox.environment = {}
    provider._config = provider._load_config()
    assert provider._config["max_shell_sessions"] is None
    assert "MAX_SHELL_SESSIONS" not in provider._config["environment"]
    monkeypatch.setattr(local_mod.LocalContainerBackend, "_detect_runtime", lambda _self: "docker")
    backend = provider._create_backend()
    if remote:
        payload = {
            "sandbox_id": "example",
            "sandbox_url": "http://sandbox:8080",
            "max_shell_sessions": persisted_capacity,
            "max_bash_sessions": 50,
            "container_id": "pod-a",
            "service_pod_uid": "pod-a",
            "status": "Running",
            "pod_ready": True,
            "sandbox_crash_looping": False,
        }

        def get(url, **_kwargs):
            data = {"sandboxes": [payload], "count": 1} if url.endswith("/api/sandboxes") else payload
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: data)

        monkeypatch.setattr(remote_mod.requests, "get", get)
    else:
        monkeypatch.setattr(backend, "_is_container_running", lambda _name: True)
        monkeypatch.setattr(local_mod, "wait_for_sandbox_ready", lambda *_a, **_kw: True)
        monkeypatch.setattr(local_mod.subprocess, "run", lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="sandbox-example\n"))
        inspection = local_mod._ContainerInspection(
            created_at=1.0,
            host_port=18080,
            image="sandbox:latest",
            networks=frozenset({"bridge"}),
            labels={"deerflow.role": "sandbox", "deerflow.sandbox_id": "example", "deerflow.network_mode": "open"},
            max_shell_sessions=persisted_capacity,
        )
        monkeypatch.setattr(backend, "_batch_inspect", lambda *_a, **_kw: {"sandbox-example": inspection})

    discovered = backend.discover("example")
    assert discovered is not None
    assert discovered.requires_replacement is (persisted_capacity < 9)
    listed = backend.list_running()
    assert len(listed) == 1
    assert listed[0].requires_replacement is (persisted_capacity < 9)


@pytest.mark.parametrize("remote", [False, True], ids=["docker", "provisioner"])
def test_backend_generated_capacity_stays_out_of_the_forwarded_map(monkeypatch, remote):
    """The provisioner scores its entry budget against operator keys, so owned keys stop at the provider."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    app_config = SimpleNamespace(
        sandbox=SandboxConfig(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            container_prefix="sandbox",
            provisioner_url="http://provisioner:8002" if remote else None,
            environment={"DISABLE_JUPYTER": "true"},
        ),
        stream_bridge=None,
        subagent_runtime=SimpleNamespace(max_running=12),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
    provider._config = provider._load_config()
    assert provider._config["environment"]["AIO_BASH_MAX_SESSIONS"] == "50"
    assert provider._config["environment"]["MAX_SHELL_SESSIONS"] == "13"

    backend = provider._create_backend()

    if remote:
        assert backend._environment == {"DISABLE_JUPYTER": "true"}
        assert backend._max_shell_sessions == 13
    else:
        assert backend._environment["MAX_SHELL_SESSIONS"] == "13"
        assert backend._environment["AIO_BASH_MAX_SESSIONS"] == "50"


def test_sandbox_config_declares_provisioner_url():
    """A documented provisioner key must not live only in ``model_extra``."""
    configured = SandboxConfig(
        use="deerflow.community.aio_sandbox:AioSandboxProvider",
        provisioner_url="http://provisioner:8002",
    )

    assert "provisioner_url" in SandboxConfig.model_fields
    assert configured.provisioner_url == "http://provisioner:8002"
    assert "provisioner_url" not in (configured.model_extra or {})


@pytest.mark.parametrize("value", [False, 0, 123], ids=["bool", "int-zero", "int"])
def test_sandbox_config_rejects_non_string_provisioner_url(value):
    """Declaring the field rejects non-string scalars at load time.

    Previously they stayed in ``model_extra`` and either selected local mode
    (``False``/``0``) or failed later inside the remote backend.
    """
    with pytest.raises(ValidationError):
        SandboxConfig(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            provisioner_url=value,
        )


def _warned_about_missing_provisioner_url(caplog):
    logger_name = "deerflow.community.aio_sandbox.aio_sandbox_provider"
    return [record for record in caplog.records if record.name == logger_name and record.levelno == logging.WARNING and "provisioner_url is empty" in record.getMessage()]


@pytest.mark.parametrize(
    "overrides",
    [{"provisioner_uri": "http://provisioner:8002"}, {"provisioner_url": ""}],
    ids=["misspelled-key", "explicit-empty-url"],
)
def test_create_backend_warns_when_provisioner_url_is_missing_or_misspelled(monkeypatch, caplog, overrides):
    """A key without a usable URL usually means the URL key was misspelled."""
    from deerflow.community.aio_sandbox import aio_sandbox_provider as aio_mod
    from deerflow.community.aio_sandbox import local_backend as local_mod

    app_config = SimpleNamespace(
        sandbox=SandboxConfig(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            provisioner_api_key="test-key",
            **overrides,
        ),
        stream_bridge=None,
        subagent_runtime=SimpleNamespace(max_running=3),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    monkeypatch.setattr(local_mod.LocalContainerBackend, "_detect_runtime", lambda _self: "docker")
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
    provider._config = provider._load_config()

    with caplog.at_level(logging.WARNING, logger="deerflow.community.aio_sandbox.aio_sandbox_provider"):
        backend = provider._create_backend()

    assert isinstance(backend, local_mod.LocalContainerBackend)
    warnings = _warned_about_missing_provisioner_url(caplog)
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "provisioner_api_key" in message
    assert "restart the Gateway" in message
    assert "rerun the launcher" in message


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"provisioner_api_key": ""},
        {"provisioner_api_key": "   "},
        {"provisioner_api_key": "\n"},
        {"provisioner_uri": "http://provisioner:8002"},
    ],
    ids=["no-key", "empty-key", "whitespace-key", "newline-key", "misspelled-key-without-api-key"],
)
def test_create_backend_does_not_warn_without_a_usable_api_key(monkeypatch, caplog, overrides):
    from deerflow.community.aio_sandbox import aio_sandbox_provider as aio_mod
    from deerflow.community.aio_sandbox import local_backend as local_mod

    app_config = SimpleNamespace(
        sandbox=SandboxConfig(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            **overrides,
        ),
        stream_bridge=None,
        subagent_runtime=SimpleNamespace(max_running=3),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    monkeypatch.setattr(local_mod.LocalContainerBackend, "_detect_runtime", lambda _self: "docker")
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
    provider._config = provider._load_config()

    with caplog.at_level(logging.WARNING, logger="deerflow.community.aio_sandbox.aio_sandbox_provider"):
        backend = provider._create_backend()

    assert isinstance(backend, local_mod.LocalContainerBackend)
    assert not _warned_about_missing_provisioner_url(caplog)


def test_create_backend_does_not_warn_when_provisioner_url_is_set(monkeypatch, caplog):
    from deerflow.community.aio_sandbox import aio_sandbox_provider as aio_mod
    from deerflow.community.aio_sandbox import remote_backend as remote_mod

    app_config = SimpleNamespace(
        sandbox=SandboxConfig(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            provisioner_url="http://provisioner:8002",
            provisioner_api_key="test-key",
        ),
        stream_bridge=None,
        subagent_runtime=SimpleNamespace(max_running=3),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
    provider._config = provider._load_config()

    with caplog.at_level(logging.WARNING, logger="deerflow.community.aio_sandbox.aio_sandbox_provider"):
        backend = provider._create_backend()

    assert isinstance(backend, remote_mod.RemoteSandboxBackend)
    assert not _warned_about_missing_provisioner_url(caplog)


def test_quoted_whitespace_provisioner_url_keeps_launcher_mode_parity(monkeypatch, caplog):
    """The launcher treats any quoted string as nonempty, so the provider does too.

    ``health.resolve_provisioner_url`` and ``lark_cli`` strip the value and
    disagree instead. Normalizing here would make the provider diverge from the
    launcher, which also decides whether to mount the Docker socket; that
    known limitation is out of scope for this change.
    """
    from deerflow.community.aio_sandbox import aio_sandbox_provider as aio_mod
    from deerflow.community.aio_sandbox import remote_backend as remote_mod

    app_config = SimpleNamespace(
        sandbox=SandboxConfig(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            provisioner_url="   ",
            provisioner_api_key="test-key",
        ),
        stream_bridge=None,
        subagent_runtime=SimpleNamespace(max_running=3),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
    provider._config = provider._load_config()

    with caplog.at_level(logging.WARNING, logger="deerflow.community.aio_sandbox.aio_sandbox_provider"):
        backend = provider._create_backend()

    assert isinstance(backend, remote_mod.RemoteSandboxBackend)
    assert not _warned_about_missing_provisioner_url(caplog)


def test_provisioner_backend_rejects_an_unusable_environment_at_startup(monkeypatch):
    """A map the provisioner would refuse must fail where the operator can see the setting name."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    app_config = SimpleNamespace(
        sandbox=SandboxConfig(
            use="deerflow.community.aio_sandbox:AioSandboxProvider",
            container_prefix="sandbox",
            provisioner_url="http://provisioner:8002",
            environment={f"OPERATOR_{index}": "true" for index in range(33)},
        ),
        stream_bridge=None,
        subagent_runtime=SimpleNamespace(max_running=3),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
    provider._config = provider._load_config()

    with pytest.raises(ValueError, match=r"sandbox\.environment carries 33 entries; the provisioner applies at most 32"):
        provider._create_backend()


def test_load_config_rejects_shell_capacity_below_subagent_runtime(monkeypatch):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    sandbox_config = SandboxConfig(
        use="deerflow.community.aio_sandbox:AioSandboxProvider",
        environment={"MAX_SHELL_SESSIONS": "12"},
    )
    app_config = SimpleNamespace(
        sandbox=sandbox_config,
        stream_bridge=None,
        subagent_runtime=SimpleNamespace(max_running=12),
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: app_config)
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)

    with pytest.raises(ValueError, match=r"at least subagent_runtime\.max_running \+ 1"):
        provider._load_config()


@pytest.mark.parametrize(
    ("backend_is_local", "override", "expected"),
    [
        (True, None, True),
        (False, None, False),
        (True, False, False),
        (False, True, True),
    ],
)
def test_thread_data_mounts_override_precedes_backend_detection(backend_is_local, override, expected):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
    provider._config = {} if override is None else {"thread_data_mounts": override}
    provider._backend = object.__new__(aio_mod.LocalContainerBackend) if backend_is_local else object()

    assert provider.uses_thread_data_mounts is expected


# ── ensure_thread_dirs ───────────────────────────────────────────────────────


def test_ensure_thread_dirs_creates_acp_workspace(tmp_path):
    """ACP workspace directory must be created alongside user-data dirs."""
    paths = Paths(base_dir=tmp_path)
    paths.ensure_thread_dirs("thread-1")

    assert (tmp_path / "threads" / "thread-1" / "user-data" / "workspace").exists()
    assert (tmp_path / "threads" / "thread-1" / "user-data" / "uploads").exists()
    assert (tmp_path / "threads" / "thread-1" / "user-data" / "outputs").exists()
    assert (tmp_path / "threads" / "thread-1" / "acp-workspace").exists()


def test_ensure_thread_dirs_acp_workspace_is_world_writable(tmp_path):
    """ACP workspace must be chmod 0o777 so the ACP subprocess can write into it."""
    paths = Paths(base_dir=tmp_path)
    paths.ensure_thread_dirs("thread-2")

    acp_dir = tmp_path / "threads" / "thread-2" / "acp-workspace"
    mode = oct(acp_dir.stat().st_mode & 0o777)
    assert mode == oct(0o777)


def test_host_thread_dir_rejects_invalid_thread_id(tmp_path):
    paths = Paths(base_dir=tmp_path)

    with pytest.raises(ValueError, match="Invalid thread_id"):
        paths.host_thread_dir("../escape")


# ── _get_thread_mounts ───────────────────────────────────────────────────────


def _make_provider(tmp_path):
    """Build a minimal AioSandboxProvider instance without starting the idle checker.

    ``tmp_path`` is accepted and ignored: ownership no longer lives on disk. Each
    provider gets its own in-process ownership store, so it owns every sandbox it
    tracks — cross-instance behaviour is covered in
    ``test_sandbox_orphan_reconciliation.py`` (shared store) and
    ``test_sandbox_ownership_store.py`` (store contract).
    """
    from deerflow.community.aio_sandbox.quarantine import SandboxQuarantine
    from deerflow.config.sandbox_config import SandboxOwnershipConfig
    from deerflow.sandbox.ownership.memory import MemoryOwnershipStore

    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    with patch.object(aio_mod.AioSandboxProvider, "_start_idle_checker"):
        provider = aio_mod.AioSandboxProvider.__new__(aio_mod.AioSandboxProvider)
        provider._config = {"command_timeout": 600.0, "idle_timeout": 600, "replicas": 3}
        provider._backend = SimpleNamespace()
        provider._quarantine = SandboxQuarantine(tmp_path / "quarantine", "test")
        provider._sandboxes = {}
        provider._active_sandbox_identity = {}
        provider._warm_pool_identity = {}
        provider._local_teardown = set()
        provider._unowned_since = {}
        provider._acquire_epoch = {}
        provider._acquire_epoch_counter = 0
        provider._acquire_inflight = {}
        provider._acquire_serializer = AcquireSerializer(thread_name_prefix="aio-sandbox-lock-wait")
        provider._acquire_worker_executor = aio_mod.ThreadPoolExecutor(thread_name_prefix="aio-sandbox-owned-worker-test")
        provider._lock = MagicMock()
        provider._idle_checker_stop = MagicMock()
        provider._renewal_stop = MagicMock()
        provider._renewal_thread = None
        provider._owner_id = "test-worker"
        provider._ownership_config = SandboxOwnershipConfig()
        provider._ownership = MemoryOwnershipStore(owner_id="test-worker", ttl_seconds=600)
    return provider


def test_get_thread_mounts_includes_acp_workspace(tmp_path, monkeypatch):
    """_get_thread_mounts must include /mnt/acp-workspace (read-only) for docker sandbox."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "get_effective_user_id", lambda: None)

    mounts = aio_mod.AioSandboxProvider._get_thread_mounts("thread-3")

    container_paths = {m[1]: (m[0], m[2]) for m in mounts}

    assert "/mnt/acp-workspace" in container_paths, "ACP workspace mount is missing"
    expected_host = str(tmp_path / "threads" / "thread-3" / "acp-workspace")
    actual_host, read_only = container_paths["/mnt/acp-workspace"]
    assert actual_host == expected_host
    assert read_only is True, "ACP workspace should be read-only inside the sandbox"


def test_get_thread_mounts_includes_user_data_dirs(tmp_path, monkeypatch):
    """Baseline: user-data mounts must still be present after the ACP workspace change."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))

    mounts = aio_mod.AioSandboxProvider._get_thread_mounts("thread-4")
    container_paths = {m[1] for m in mounts}

    assert "/mnt/user-data/workspace" in container_paths
    assert "/mnt/user-data/uploads" in container_paths
    assert "/mnt/user-data/outputs" in container_paths


def test_get_thread_mounts_uses_explicit_user_id(tmp_path, monkeypatch):
    """Channel runs must mount the same user bucket used for artifact delivery."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "get_effective_user_id", lambda: "default")

    mounts = aio_mod.AioSandboxProvider._get_thread_mounts("thread-4", user_id="ou-user")
    container_paths = {container_path: host_path for host_path, container_path, _ in mounts}

    assert container_paths["/mnt/user-data/workspace"] == str(tmp_path / "users" / "ou-user" / "threads" / "thread-4" / "user-data" / "workspace")
    assert container_paths["/mnt/user-data/uploads"] == str(tmp_path / "users" / "ou-user" / "threads" / "thread-4" / "user-data" / "uploads")
    assert container_paths["/mnt/user-data/outputs"] == str(tmp_path / "users" / "ou-user" / "threads" / "thread-4" / "user-data" / "outputs")


def test_get_lark_cli_runtime_mounts_uses_user_auth_dirs(tmp_path, monkeypatch):
    """Sandbox lark-cli commands must read the same auth dirs as Settings."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    lark_cli = importlib.import_module("deerflow.integrations.lark_cli")
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "get_effective_user_id", lambda: "default")
    runtime_dir = tmp_path / "integrations" / "lark-cli" / "sandbox-cli"
    runtime_dir.mkdir(parents=True)

    mounts = aio_mod.AioSandboxProvider._get_lark_cli_runtime_mounts(user_id="alice")
    mount_order = [container_path for _host_path, container_path, _read_only in mounts]
    container_paths = {container_path: (host_path, read_only) for host_path, container_path, read_only in mounts}

    assert container_paths[lark_cli.LARK_CLI_SANDBOX_CONFIG_DIR] == (
        str(tmp_path / "users" / "alice" / "integrations" / "lark-cli" / "config"),
        True,
    )
    assert container_paths[f"{lark_cli.LARK_CLI_SANDBOX_CONFIG_DIR}/locks"] == (
        str(tmp_path / "users" / "alice" / "integrations" / "lark-cli" / "config" / "locks"),
        False,
    )
    assert mount_order.index(lark_cli.LARK_CLI_SANDBOX_CONFIG_DIR) < mount_order.index(lark_cli.LARK_CLI_SANDBOX_LOCKS_DIR)
    assert container_paths[lark_cli.LARK_CLI_SANDBOX_DATA_DIR] == (
        str(tmp_path / "users" / "alice" / "integrations" / "lark-cli" / "data"),
        False,
    )
    config_dir = tmp_path / "users" / "alice" / "integrations" / "lark-cli" / "config"
    locks_dir = config_dir / "locks"
    data_dir = tmp_path / "users" / "alice" / "integrations" / "lark-cli" / "data"
    if os.name == "nt":
        # NTFS cannot represent POSIX modes; the contract the credential-tree
        # hardener establishes on Windows is an owner-only inheritable DACL.
        owner_sid = _windows_acl_owner_sid(config_dir)
        for hardened in (config_dir, locks_dir, data_dir):
            assert _windows_acl_sids(hardened) == {owner_sid}
    else:
        assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(locks_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
    assert container_paths["/mnt/integrations/lark-cli/runtime"] == (
        str(runtime_dir),
        True,
    )


def test_get_user_skill_mounts_mounts_only_global_integrations(tmp_path, monkeypatch):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    skills_root = tmp_path / "skills"
    (skills_root / "public").mkdir(parents=True)
    config = SimpleNamespace(
        skills=SimpleNamespace(
            get_skills_path=lambda: skills_root,
            container_path="/mnt/skills",
        )
    )
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: config)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path / "home"))

    alice = {container: host for host, container, _read_only in aio_mod.AioSandboxProvider._get_user_skill_mounts(user_id="alice")}
    bob = {container: host for host, container, _read_only in aio_mod.AioSandboxProvider._get_user_skill_mounts(user_id="bob")}

    assert set(alice) == {"/mnt/skills/integrations"}
    assert set(bob) == {"/mnt/skills/integrations"}
    assert alice["/mnt/skills/integrations"] != bob["/mnt/skills/integrations"]
    assert alice["/mnt/skills/integrations"] == str(tmp_path / "home" / "users" / "alice" / "skills_view" / "integrations")
    assert bob["/mnt/skills/integrations"] == str(tmp_path / "home" / "users" / "bob" / "skills_view" / "integrations")


def test_get_extra_mounts_provisioner_payload_has_unique_container_paths(tmp_path, monkeypatch, provisioner_module):
    """Full AIO mount composition must not send duplicate paths to provisioner."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    lark_cli = importlib.import_module("deerflow.integrations.lark_cli")
    remote_backend = importlib.import_module("deerflow.community.aio_sandbox.remote_backend")
    skills_root = tmp_path / "skills"
    (skills_root / "public").mkdir(parents=True)
    home = tmp_path / "home"
    config = SimpleNamespace(
        skills=SimpleNamespace(
            get_skills_path=lambda: skills_root,
            container_path="/mnt/skills",
        )
    )
    runtime_dir = home / "integrations" / "lark-cli" / "sandbox-cli"
    runtime_dir.mkdir(parents=True)

    monkeypatch.setattr(aio_mod, "get_app_config", lambda: config)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=home))
    monkeypatch.setattr(aio_mod, "get_effective_user_id", lambda: "default")
    monkeypatch.setattr(remote_backend, "user_should_see_legacy_skills", lambda *_args, **_kwargs: False)

    provider = _make_provider(tmp_path)
    provider._config["skills_container_path"] = config.skills.container_path
    mounts = provider._get_extra_mounts("thread-1", user_id="alice")
    container_paths = [container for _host, container, _read_only in mounts]

    assert len(container_paths) == len(set(container_paths))
    assert "/mnt/skills/custom" in container_paths
    assert "/mnt/skills/integrations" in container_paths
    assert lark_cli.LARK_CLI_SANDBOX_CONFIG_DIR in container_paths
    assert lark_cli.LARK_CLI_SANDBOX_LOCKS_DIR in container_paths
    assert lark_cli.LARK_CLI_SANDBOX_DATA_DIR in container_paths
    assert lark_cli.LARK_CLI_SANDBOX_RUNTIME_DIR in container_paths

    payload = remote_backend._provisioner_extra_mounts_payload(mounts)
    payload_paths = [str(item["container_path"]) for item in payload]
    assert len(payload_paths) == len(set(payload_paths))
    assert payload_paths.index(lark_cli.LARK_CLI_SANDBOX_CONFIG_DIR) < payload_paths.index(lark_cli.LARK_CLI_SANDBOX_LOCKS_DIR)

    provisioner_module.DEER_FLOW_HOST_BASE_DIR = str(home)
    validated = provisioner_module._validated_extra_mounts([provisioner_module.ExtraMount(**item) for item in payload])
    validated_paths = [mount.container_path for mount in validated]

    assert len(validated_paths) == len(set(validated_paths))
    assert set(validated_paths) == {
        "/mnt/acp-workspace",
        "/mnt/skills/public",
        "/mnt/skills/custom",
        "/mnt/skills/legacy",
        "/mnt/skills/integrations",
        lark_cli.LARK_CLI_SANDBOX_CONFIG_DIR,
        lark_cli.LARK_CLI_SANDBOX_LOCKS_DIR,
        lark_cli.LARK_CLI_SANDBOX_DATA_DIR,
        lark_cli.LARK_CLI_SANDBOX_RUNTIME_DIR,
    }


def test_thread_skill_projection_mounts_all_categories(
    tmp_path,
    monkeypatch,
):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    paths = Paths(base_dir=tmp_path / "home")
    projection_root = paths.thread_skills_view_dir(
        "thread-policy",
        user_id="alice",
    )
    for category in ("public", "custom", "legacy", "integrations"):
        (projection_root / category).mkdir(parents=True, exist_ok=True)
    config = SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills"))
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: config)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: paths)

    mounts = aio_mod.AioSandboxProvider._get_skills_mounts(
        "thread-policy",
        user_id="alice",
    )

    assert {container_path: host_path for host_path, container_path, _ in mounts} == {f"/mnt/skills/{category}": str(projection_root / category) for category in ("public", "custom", "legacy", "integrations")}
    assert all(read_only for _host, _container, read_only in mounts)


def test_thread_skill_projection_uses_distinct_sandbox_identity(
    tmp_path,
    monkeypatch,
):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    paths = Paths(base_dir=tmp_path / "home")
    monkeypatch.setattr(aio_mod, "get_paths", lambda: paths)
    monkeypatch.setattr(
        aio_mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )
    provider = _make_provider(tmp_path)

    shared_id = provider._sandbox_id_for_thread("thread-policy", "alice")
    paths.thread_skills_view_dir(
        "thread-policy",
        user_id="alice",
    ).mkdir(parents=True)
    policy_id = provider._sandbox_id_for_thread("thread-policy", "alice")

    assert policy_id != shared_id
    assert policy_id == provider._sandbox_id_for_thread("thread-policy", "alice")
    assert policy_id != provider._deterministic_sandbox_id(
        "thread-policy:agent-skills-v1",
        "alice",
    )


def test_subagent_skill_scope_keeps_aio_data_mounts_on_the_parent_thread(tmp_path, monkeypatch):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    paths = Paths(base_dir=tmp_path / "home")
    monkeypatch.setattr(aio_mod, "get_paths", lambda: paths)
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")))
    provider = _make_provider(tmp_path)
    thread_id = "thread-policy"
    user_id = "alice"
    scope = SkillSandboxScope(thread_id, {"specialist"})

    with pytest.raises(aio_mod.SandboxRuntimeError, match="skill projection is missing"):
        provider._get_skills_mounts(scope, user_id=user_id)

    root = paths.thread_skills_view_dir(scope, user_id=user_id)
    categories = ("public", "custom", "legacy", "integrations")
    for category in categories:
        (root / category).mkdir(parents=True)
    paths.thread_skills_view_dir(thread_id, user_id=user_id).mkdir()

    assert provider._sandbox_id_for_thread(scope, user_id) != provider._sandbox_id_for_thread(thread_id, user_id)
    assert provider._get_thread_mounts(scope, user_id=user_id) == provider._get_thread_mounts(thread_id, user_id=user_id)
    assert set(provider._get_skills_mounts(scope, user_id=user_id)) == {(str(root / category), f"/mnt/skills/{category}", True) for category in categories}


def test_subagent_skill_scope_shares_aio_file_operation_lock_for_thread_data(tmp_path, monkeypatch):
    import threading

    from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo
    from deerflow.sandbox.file_operation_lock import get_file_operation_lock

    def _build_provider(*, thread_data_mounts: bool | None, mounts=(), remote_backend: bool = False):
        from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend

        p = _make_provider(tmp_path)
        p._config["thread_data_mounts"] = thread_data_mounts
        p._config["mounts"] = list(mounts)
        if remote_backend:
            p._backend = RemoteSandboxBackend.__new__(RemoteSandboxBackend)
        p._lock = threading.Lock()
        p._sandbox_infos = {}
        p._warm_pool = {}
        p._thread_sandboxes = {}
        p._last_activity = {}
        p._acquire_inflight = {}
        monkeypatch.setattr(p, "_check_sandbox_reuse_policy", lambda info, user_id: None)
        monkeypatch.setattr(p, "_publish_ownership", lambda sandbox_id: 1)
        return p

    shared_host_dir = tmp_path / "shared-project"
    shared_user_data_root = tmp_path / "shared-user-data-root"
    shared_user_data_dir = tmp_path / "shared-user-data"
    readonly_host_dir = tmp_path / "readonly-data"
    shared_host_dir.mkdir()
    shared_user_data_root.mkdir()
    shared_user_data_dir.mkdir()
    readonly_host_dir.mkdir()
    configured_mounts = [
        SimpleNamespace(host_path=str(shared_host_dir), container_path="/mnt/project", read_only=False),
        SimpleNamespace(host_path=str(shared_user_data_root), container_path="/mnt/user-data", read_only=False),
        SimpleNamespace(host_path=str(shared_user_data_dir), container_path="/mnt/user-data/shared", read_only=False),
        SimpleNamespace(host_path=str(readonly_host_dir), container_path="/mnt/readonly", read_only=True),
    ]
    provider = _build_provider(thread_data_mounts=True, mounts=configured_mounts)

    thread_id = "thread-shared"
    scope_b = SkillSandboxScope(thread_id, {"specialist"})

    id_a = provider._register_created_sandbox(
        thread_id,
        "aio-lead-1",
        SandboxInfo(sandbox_id="aio-lead-1", sandbox_url="http://127.0.0.1:8081"),
        user_id="alice",
    )
    id_b = provider._register_created_sandbox(
        scope_b,
        "aio-sub-1",
        SandboxInfo(sandbox_id="aio-sub-1", sandbox_url="http://127.0.0.1:8082"),
        user_id="alice",
    )
    id_other_thread = provider._register_created_sandbox(
        "thread-other",
        "aio-other-thread",
        SandboxInfo(sandbox_id="aio-other-thread", sandbox_url="http://127.0.0.1:8083"),
        user_id="alice",
    )
    id_other_user = provider._register_created_sandbox(
        thread_id,
        "aio-other-user",
        SandboxInfo(sandbox_id="aio-other-user", sandbox_url="http://127.0.0.1:8084"),
        user_id="bob",
    )

    sandbox_a = provider.get(id_a)
    sandbox_b = provider.get(id_b)
    sandbox_other_thread = provider.get(id_other_thread)
    sandbox_other_user = provider.get(id_other_user)
    assert sandbox_a is not None
    assert sandbox_b is not None
    assert sandbox_other_thread is not None
    assert sandbox_other_user is not None

    lock_a = get_file_operation_lock(sandbox_a, "/mnt/user-data/workspace/shared.txt")
    lock_b = get_file_operation_lock(sandbox_b, "//mnt/user-data/workspace/./shared.txt")
    assert lock_a is lock_b
    assert lock_a is not get_file_operation_lock(sandbox_other_thread, "/mnt/user-data/workspace/shared.txt")
    assert lock_a is not get_file_operation_lock(sandbox_other_user, "/mnt/user-data/workspace/shared.txt")
    # Writable shared host mounts synchronize across skill-scoped and cross-thread containers,
    # including exact /mnt/user-data mounts (for paths outside built-in workspace/uploads/outputs)
    # and custom mounts nested below /mnt/user-data.
    mount_lock_a = get_file_operation_lock(sandbox_a, "/mnt/project/app.py")
    assert mount_lock_a is get_file_operation_lock(sandbox_b, "//mnt/project/./app.py")
    assert mount_lock_a is get_file_operation_lock(sandbox_other_thread, "/mnt/project/app.py")
    exact_root_lock = get_file_operation_lock(sandbox_a, "/mnt/user-data/extra.txt")
    assert exact_root_lock is get_file_operation_lock(sandbox_other_thread, "//mnt/user-data/./extra.txt")
    assert exact_root_lock is get_file_operation_lock(sandbox_other_user, "/mnt/user-data/extra.txt")
    user_data_mount_lock = get_file_operation_lock(sandbox_a, "/mnt/user-data/shared/notes.md")
    assert user_data_mount_lock is get_file_operation_lock(sandbox_other_thread, "//mnt/user-data/shared/./notes.md")
    assert user_data_mount_lock is get_file_operation_lock(sandbox_other_user, "/mnt/user-data/shared/notes.md")
    assert user_data_mount_lock is not exact_root_lock
    # Provider-generated writable per-user mounts (Lark CLI data/locks) synchronize
    # across same-user containers and stay isolated across users.
    lark_lock_a = get_file_operation_lock(sandbox_a, "/mnt/integrations/lark-cli/data/tokens.json")
    assert lark_lock_a is get_file_operation_lock(sandbox_b, "/mnt/integrations/lark-cli/data/tokens.json")
    assert lark_lock_a is get_file_operation_lock(sandbox_other_thread, "/mnt/integrations/lark-cli/data/tokens.json")
    assert lark_lock_a is not get_file_operation_lock(sandbox_other_user, "/mnt/integrations/lark-cli/data/tokens.json")
    # Read-only mounts and container-private files stay isolated per sandbox container.
    assert get_file_operation_lock(sandbox_a, "/mnt/readonly/data.txt") is not get_file_operation_lock(sandbox_b, "/mnt/readonly/data.txt")
    assert get_file_operation_lock(sandbox_a, "/tmp/scratch.txt") is not get_file_operation_lock(sandbox_b, "/tmp/scratch.txt")

    # On a remote provisioner backend with default thread_data_mounts=None
    # (uses_thread_data_mounts=False), sibling pods for the same thread still
    # mount the shared per-thread /mnt/user-data volume and Pattern A Lark CLI
    # mounts, while local config.mounts and Pattern B broker mounts stay isolated.
    remote_provider = _build_provider(thread_data_mounts=None, mounts=configured_mounts, remote_backend=True)
    assert remote_provider.uses_thread_data_mounts is False
    rid_a = remote_provider._register_created_sandbox(
        thread_id,
        "aio-remote-1",
        SandboxInfo(sandbox_id="aio-remote-1", sandbox_url="http://127.0.0.1:8091", lark_cli_broker=False),
        user_id="alice",
    )
    rid_b = remote_provider._register_created_sandbox(
        scope_b,
        "aio-remote-2",
        SandboxInfo(sandbox_id="aio-remote-2", sandbox_url="http://127.0.0.1:8092", lark_cli_broker=False),
        user_id="alice",
    )
    rid_other = remote_provider._register_created_sandbox(
        "thread-broker",
        "aio-remote-broker",
        SandboxInfo(sandbox_id="aio-remote-broker", sandbox_url="http://127.0.0.1:8093", lark_cli_broker=True),
        user_id="alice",
    )
    remote_a = remote_provider.get(rid_a)
    remote_b = remote_provider.get(rid_b)
    remote_broker = remote_provider.get(rid_other)
    assert remote_a is not None
    assert remote_b is not None
    assert remote_broker is not None
    remote_thread_lock = get_file_operation_lock(remote_a, "/mnt/user-data/workspace/shared.txt")
    assert remote_thread_lock is get_file_operation_lock(remote_b, "//mnt/user-data/workspace/./shared.txt")
    assert remote_thread_lock is not get_file_operation_lock(remote_broker, "/mnt/user-data/workspace/shared.txt")
    assert get_file_operation_lock(remote_a, "/mnt/project/app.py") is not get_file_operation_lock(remote_b, "/mnt/project/app.py")
    remote_lark_lock = get_file_operation_lock(remote_a, "/mnt/integrations/lark-cli/data/tokens.json")
    assert remote_lark_lock is get_file_operation_lock(remote_b, "/mnt/integrations/lark-cli/data/tokens.json")
    assert remote_lark_lock is not get_file_operation_lock(remote_broker, "/mnt/integrations/lark-cli/data/tokens.json")

    # Non-local/non-remote custom backends with thread_data_mounts=False stay isolated.
    isolated_provider = _build_provider(thread_data_mounts=False, mounts=())
    isolated_provider._backend = SimpleNamespace()
    iso_a_id = isolated_provider._register_created_sandbox(
        thread_id,
        "aio-iso-1",
        SandboxInfo(sandbox_id="aio-iso-1", sandbox_url="http://127.0.0.1:8094"),
        user_id="alice",
    )
    iso_b_id = isolated_provider._register_created_sandbox(
        scope_b,
        "aio-iso-2",
        SandboxInfo(sandbox_id="aio-iso-2", sandbox_url="http://127.0.0.1:8095"),
        user_id="alice",
    )
    iso_a = isolated_provider.get(iso_a_id)
    iso_b = isolated_provider.get(iso_b_id)
    assert iso_a is not None
    assert iso_b is not None
    assert get_file_operation_lock(iso_a, "/mnt/user-data/workspace/shared.txt") is not get_file_operation_lock(iso_b, "/mnt/user-data/workspace/shared.txt")


def test_policy_scoped_sandbox_identity_changes_with_skills_container_root(
    tmp_path,
    monkeypatch,
):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    paths = Paths(base_dir=tmp_path / "home")
    paths.thread_skills_view_dir(
        "thread-policy",
        user_id="alice",
    ).mkdir(parents=True)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: paths)
    config = SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills"))
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: config)
    provider = _make_provider(tmp_path)

    default_root_id = provider._sandbox_id_for_thread(
        "thread-policy",
        "alice",
    )
    config.skills.container_path = "/custom-skills"
    provider._config["skills_container_path"] = config.skills.container_path
    custom_root_id = provider._sandbox_id_for_thread(
        "thread-policy",
        "alice",
    )

    assert custom_root_id != default_root_id


def test_shared_sandbox_identity_changes_when_custom_skills_root_changes(
    tmp_path,
    monkeypatch,
):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    paths = Paths(base_dir=tmp_path / "home")
    monkeypatch.setattr(aio_mod, "get_paths", lambda: paths)
    config = SimpleNamespace(skills=SimpleNamespace(container_path="/custom-skills-a"))
    monkeypatch.setattr(aio_mod, "get_app_config", lambda: config)
    provider = _make_provider(tmp_path)
    provider._config["skills_container_path"] = config.skills.container_path

    first_root_id = provider._sandbox_id_for_thread(
        "thread-shared",
        "alice",
    )
    config.skills.container_path = "/custom-skills-b"
    provider._config["skills_container_path"] = config.skills.container_path
    second_root_id = provider._sandbox_id_for_thread(
        "thread-shared",
        "alice",
    )

    assert second_root_id != first_root_id


@pytest.mark.parametrize("active_holder", [False, True], ids=["idle", "in-use"])
def test_cached_sandbox_is_replaced_when_expected_identity_changes(
    tmp_path,
    monkeypatch,
    active_holder,
):
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider, sandbox, aio_mod = _make_provider_with_active_sandbox(tmp_path, "stale-root-id")
    provider._config["skills_container_path"] = "/custom-skills"
    provider._thread_sandboxes = {("alice", "thread-shared"): "stale-root-id"}
    monkeypatch.setattr(
        provider,
        "_sandbox_id_for_thread",
        lambda *_args, **_kwargs: "new-root-id",
    )
    manager = get_sandbox_lease_manager(provider)
    try:
        if active_holder:
            provider._active_sandbox_identity["stale-root-id"] = ("alice", "thread-shared")
            manager.retain("live-run", "stale-root-id", thread_id="thread-shared", user_id="alice")
            with pytest.raises(aio_mod.SandboxPolicyReplacementDeferredError, match="outdated skills identity"):
                provider._reuse_in_process_sandbox("thread-shared", user_id="alice")
            assert provider.get("stale-root-id") is sandbox
            sandbox.close.assert_not_called()
            provider._backend.destroy.assert_not_called()
            manager.release("live-run")
        else:
            info = provider._sandbox_infos["stale-root-id"]
            assert provider._reuse_in_process_sandbox("thread-shared", user_id="alice") is None
            sandbox.close.assert_called_once_with()
            provider._backend.destroy.assert_called_once_with(info)
            assert "stale-root-id" not in provider._sandboxes
            assert ("alice", "thread-shared") not in provider._thread_sandboxes
    finally:
        provider.reset()
        provider._ownership.close()


def test_policy_scoped_create_excludes_local_config_mounts_below_skills_root(
    tmp_path,
    monkeypatch,
):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    paths = Paths(base_dir=tmp_path / "home")
    paths.thread_skills_view_dir(
        "thread-policy",
        user_id="alice",
    ).mkdir(parents=True)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: paths)
    monkeypatch.setattr(
        aio_mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/mnt/skills")),
    )

    provider = _make_provider(tmp_path)
    provider._config = {
        "command_timeout": 600.0,
        "replicas": 3,
        "skills_container_path": "/mnt/skills",
    }
    provider._thread_locks = {}
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()
    captured: dict = {}

    backend = object.__new__(aio_mod.LocalContainerBackend)

    def _create(thread_id, sandbox_id, **kwargs):
        captured.update(kwargs)
        return aio_mod.SandboxInfo(
            sandbox_id=sandbox_id,
            sandbox_url="http://sandbox",
        )

    backend.create = _create
    provider._backend = backend
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_a, **_k: [])
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_lark_integration_active",
        staticmethod(lambda user_id=None: False),
    )
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_lark_broker_active",
        staticmethod(lambda user_id=None: False),
    )
    monkeypatch.setattr(
        provider,
        "_register_created_sandbox",
        lambda *a, **k: "sandbox-policy",
    )

    provider._create_sandbox(
        "thread-policy",
        "sandbox-policy",
        user_id="alice",
    )

    assert captured["config_mount_exclusion_root"] == "/mnt/skills"


def test_remote_create_forwards_configured_skills_container_path(
    tmp_path,
    monkeypatch,
):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config = {
        "command_timeout": 600.0,
        "replicas": 3,
        "skills_container_path": "/custom-skills",
    }
    provider._thread_locks = {}
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()
    captured: dict = {}

    backend = aio_mod.RemoteSandboxBackend("http://provisioner:8002")

    def _create(thread_id, sandbox_id, **kwargs):
        captured.update(kwargs)
        return aio_mod.SandboxInfo(
            sandbox_id=sandbox_id,
            sandbox_url="http://sandbox",
        )

    backend.create = _create
    provider._backend = backend
    monkeypatch.setattr(
        aio_mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/custom-skills")),
    )
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_a, **_k: [])
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_lark_integration_active",
        staticmethod(lambda user_id=None: False),
    )
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_lark_broker_active",
        staticmethod(lambda user_id=None: False),
    )
    monkeypatch.setattr(
        provider,
        "_register_created_sandbox",
        lambda *a, **k: "sandbox-custom-root",
    )

    provider._create_sandbox(
        "thread-custom-root",
        "sandbox-custom-root",
        user_id="alice",
    )

    assert captured["skills_container_path"] == "/custom-skills"


@pytest.mark.anyio
async def test_remote_create_async_forwards_configured_skills_container_path(
    tmp_path,
    monkeypatch,
):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config = {
        "command_timeout": 600.0,
        "replicas": 3,
        "skills_container_path": "/custom-skills",
    }
    provider._thread_locks = {}
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()
    captured: dict = {}

    backend = aio_mod.RemoteSandboxBackend("http://provisioner:8002")

    def _create(thread_id, sandbox_id, **kwargs):
        captured.update(kwargs)
        return aio_mod.SandboxInfo(
            sandbox_id=sandbox_id,
            sandbox_url="http://sandbox",
        )

    backend.create = _create
    provider._backend = backend
    monkeypatch.setattr(
        aio_mod,
        "get_app_config",
        lambda: SimpleNamespace(skills=SimpleNamespace(container_path="/custom-skills")),
    )

    async def _ready(*_args, **_kwargs):
        return True

    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready_async", _ready)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_a, **_k: [])
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_lark_integration_active",
        staticmethod(lambda user_id=None: False),
    )
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_lark_broker_active",
        staticmethod(lambda user_id=None: False),
    )
    monkeypatch.setattr(
        provider,
        "_register_created_sandbox",
        lambda *a, **k: "sandbox-custom-root",
    )

    await provider._create_sandbox_async(
        "thread-custom-root",
        "sandbox-custom-root",
        user_id="alice",
    )

    assert captured["skills_container_path"] == "/custom-skills"


def test_join_host_path_preserves_windows_drive_letter_style():
    base = r"C:\Users\demo\deer-flow\backend\.deer-flow"

    joined = join_host_path(base, "threads", "thread-9", "user-data", "outputs")

    assert joined == r"C:\Users\demo\deer-flow\backend\.deer-flow\threads\thread-9\user-data\outputs"


def test_get_thread_mounts_preserves_windows_host_path_style(tmp_path, monkeypatch):
    """Docker bind mount sources must keep Windows-style paths intact."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    monkeypatch.setenv("DEER_FLOW_HOST_BASE_DIR", r"C:\Users\demo\deer-flow\backend\.deer-flow")
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "get_effective_user_id", lambda: None)

    mounts = aio_mod.AioSandboxProvider._get_thread_mounts("thread-10")

    container_paths = {container_path: host_path for host_path, container_path, _ in mounts}

    assert container_paths["/mnt/user-data/workspace"] == r"C:\Users\demo\deer-flow\backend\.deer-flow\threads\thread-10\user-data\workspace"
    assert container_paths["/mnt/user-data/uploads"] == r"C:\Users\demo\deer-flow\backend\.deer-flow\threads\thread-10\user-data\uploads"
    assert container_paths["/mnt/user-data/outputs"] == r"C:\Users\demo\deer-flow\backend\.deer-flow\threads\thread-10\user-data\outputs"
    assert container_paths["/mnt/acp-workspace"] == r"C:\Users\demo\deer-flow\backend\.deer-flow\threads\thread-10\acp-workspace"


def test_discover_or_create_only_unlocks_when_lock_succeeds(tmp_path, monkeypatch):
    """Unlock should not run if exclusive locking itself fails."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._discover_or_create_with_lock = aio_mod.AioSandboxProvider._discover_or_create_with_lock.__get__(
        provider,
        aio_mod.AioSandboxProvider,
    )

    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(
        aio_mod,
        "_lock_file_exclusive",
        lambda _lock_file: (_ for _ in ()).throw(RuntimeError("lock failed")),
    )

    unlock_calls: list[object] = []
    monkeypatch.setattr(
        aio_mod,
        "_unlock_file",
        lambda lock_file: unlock_calls.append(lock_file),
    )

    with patch.object(provider, "_create_sandbox", return_value="sandbox-id"):
        with pytest.raises(RuntimeError, match="lock failed"):
            provider._discover_or_create_with_lock("thread-5", "sandbox-5")

    assert unlock_calls == []


@pytest.mark.anyio
async def test_acquire_async_uses_async_readiness_polling(tmp_path, monkeypatch):
    """AioSandboxProvider async creation must not use sync readiness polling."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config = {"command_timeout": 600.0, "replicas": 3}
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()
    provider._backend = SimpleNamespace(
        create=MagicMock(return_value=aio_mod.SandboxInfo(sandbox_id="sandbox-async", sandbox_url="http://sandbox")),
        destroy=MagicMock(),
        discover=MagicMock(return_value=None),
    )

    async_readiness_calls: list[tuple[str, int]] = []

    async def fake_wait_for_sandbox_ready_async(sandbox_url: str, timeout: int = 30, poll_interval: float = 1.0) -> bool:
        async_readiness_calls.append((sandbox_url, timeout))
        return True

    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready_async", fake_wait_for_sandbox_ready_async)
    monkeypatch.setattr(
        aio_mod,
        "wait_for_sandbox_ready",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("sync readiness should not be used")),
    )

    sandbox_id = await provider._create_sandbox_async("thread-async", "sandbox-async", user_id="user-async")

    assert sandbox_id == "sandbox-async"
    assert async_readiness_calls == [("http://sandbox", 60)]
    assert provider._backend.destroy.call_count == 0
    assert provider._thread_sandboxes[("user-async", "thread-async")] == "sandbox-async"


@pytest.mark.anyio
async def test_discover_or_create_with_lock_async_offloads_lock_file_open_and_close(tmp_path, monkeypatch):
    """Async lock path must not open or close lock files on the event loop."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._discover_or_create_with_lock_async = aio_mod.AioSandboxProvider._discover_or_create_with_lock_async.__get__(
        provider,
        aio_mod.AioSandboxProvider,
    )
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {("default", "thread-async-lock"): "sandbox-async-lock"}
    provider._sandboxes = {"sandbox-async-lock": aio_mod.AioSandbox(id="sandbox-async-lock", base_url="http://sandbox")}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()
    provider._backend = SimpleNamespace(discover=MagicMock(return_value=None))

    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))

    to_thread_calls: list[object] = []

    async def fake_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(func)
        return func(*args, **kwargs)

    monkeypatch.setattr(aio_mod.asyncio, "to_thread", fake_to_thread)

    sandbox_id = await provider._discover_or_create_with_lock_async("thread-async-lock", "sandbox-async-lock", user_id="default")

    assert sandbox_id == "sandbox-async-lock"
    assert aio_mod._open_lock_file in to_thread_calls
    assert any(getattr(func, "__name__", "") == "close" for func in to_thread_calls)


@pytest.mark.anyio
async def test_discover_or_create_with_lock_async_cancellation_aborts_flock_wait(tmp_path, monkeypatch):
    """A cancelled waiter must not park until a peer releases the cross-process flock."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._discover_or_create_with_lock_async = aio_mod.AioSandboxProvider._discover_or_create_with_lock_async.__get__(
        provider,
        aio_mod.AioSandboxProvider,
    )
    provider._backend = SimpleNamespace(discover=MagicMock(return_value=None))

    peer_lock = threading.Lock()
    peer_lock.acquire()
    attempt_seen = threading.Event()
    closed = threading.Event()

    class TrackedLockFile:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            self._inner.close()
            closed.set()

    def open_lock_file(lock_path):
        return TrackedLockFile(open(lock_path, "a", encoding="utf-8"))

    def try_lock(_lock_file) -> bool:
        attempt_seen.set()
        return peer_lock.acquire(blocking=False)

    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "_open_lock_file", open_lock_file)
    monkeypatch.setattr(aio_mod, "_try_lock_file_exclusive", try_lock)

    owner = asyncio.create_task(
        provider._discover_or_create_with_lock_async(
            "thread-cancel-flock-wait",
            "sandbox-cancel-flock-wait",
            user_id="default",
        )
    )
    try:
        assert await asyncio.to_thread(attempt_seen.wait, 10)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, timeout=0.5)
        assert closed.is_set()
        provider._backend.discover.assert_not_called()
    finally:
        peer_lock.release()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)


@pytest.mark.anyio
async def test_discover_or_create_with_lock_async_cancellation_keeps_file_lock_until_worker_finishes(tmp_path, monkeypatch):
    """Caller cancellation must not release the cross-process lock over an admitted worker."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._discover_or_create_with_lock_async = aio_mod.AioSandboxProvider._discover_or_create_with_lock_async.__get__(
        provider,
        aio_mod.AioSandboxProvider,
    )
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    discover_started = threading.Event()
    allow_discover = threading.Event()
    contender_acquired = threading.Event()
    release_contender = threading.Event()
    cross_process_lock = threading.Lock()

    def blocking_discover(_sandbox_id: str):
        discover_started.set()
        assert allow_discover.wait(timeout=10)
        return None

    create_calls: list[tuple[str | None, str, str | None]] = []

    async def fake_create(thread_id: str | None, sandbox_id: str, *, user_id: str | None = None) -> str:
        create_calls.append((thread_id, sandbox_id, user_id))
        return sandbox_id

    def contend_for_lock() -> None:
        cross_process_lock.acquire()
        try:
            contender_acquired.set()
            assert release_contender.wait(timeout=10)
        finally:
            cross_process_lock.release()

    provider._backend = SimpleNamespace(discover=blocking_discover)
    monkeypatch.setattr(provider, "_create_sandbox_async", fake_create)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "_try_lock_file_exclusive", lambda _lock_file: cross_process_lock.acquire(blocking=False))
    monkeypatch.setattr(aio_mod, "_unlock_file", lambda _lock_file: cross_process_lock.release())

    owner = asyncio.create_task(
        provider._discover_or_create_with_lock_async(
            "thread-cancel-flock",
            "sandbox-cancel-flock",
            user_id="default",
        )
    )
    contender = None
    try:
        assert await asyncio.to_thread(discover_started.wait, 10)
        owner.cancel()
        contender = asyncio.create_task(asyncio.to_thread(contend_for_lock))

        await asyncio.sleep(0.05)
        assert not contender_acquired.is_set(), "cross-process lock released while discover worker was still running"

        allow_discover.set()
        with pytest.raises(asyncio.CancelledError):
            await owner

        assert await asyncio.to_thread(contender_acquired.wait, 10)
        assert create_calls == []
    finally:
        allow_discover.set()
        release_contender.set()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        if contender is not None:
            await contender


@pytest.mark.anyio
async def test_discover_or_create_with_lock_async_cancellation_drains_create_before_unlock(tmp_path, monkeypatch):
    """Cancellation during create must finish the async lifecycle before releasing the flock."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._discover_or_create_with_lock_async = aio_mod.AioSandboxProvider._discover_or_create_with_lock_async.__get__(
        provider,
        aio_mod.AioSandboxProvider,
    )
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    create_started = asyncio.Event()
    allow_create = asyncio.Event()
    create_finished = asyncio.Event()
    contender_acquired = threading.Event()
    release_contender = threading.Event()
    cross_process_lock = threading.Lock()

    async def fake_create(thread_id: str | None, sandbox_id: str, *, user_id: str | None = None) -> str:
        assert thread_id == "thread-cancel-create"
        assert sandbox_id == "sandbox-cancel-create"
        assert user_id == "default"
        create_started.set()
        await allow_create.wait()
        create_finished.set()
        return sandbox_id

    def contend_for_lock() -> None:
        cross_process_lock.acquire()
        try:
            contender_acquired.set()
            assert release_contender.wait(timeout=10)
        finally:
            cross_process_lock.release()

    provider._backend = SimpleNamespace(discover=MagicMock(return_value=None))
    monkeypatch.setattr(provider, "_create_sandbox_async", fake_create)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "_try_lock_file_exclusive", lambda _lock_file: cross_process_lock.acquire(blocking=False))
    monkeypatch.setattr(aio_mod, "_unlock_file", lambda _lock_file: cross_process_lock.release())

    owner = asyncio.create_task(
        provider._discover_or_create_with_lock_async(
            "thread-cancel-create",
            "sandbox-cancel-create",
            user_id="default",
        )
    )
    contender = None
    try:
        await asyncio.wait_for(create_started.wait(), timeout=10)
        owner.cancel()
        contender = asyncio.create_task(asyncio.to_thread(contend_for_lock))

        await asyncio.sleep(0.05)
        assert not contender_acquired.is_set(), "flock released before the async create lifecycle finished"

        allow_create.set()
        with pytest.raises(asyncio.CancelledError):
            await owner

        assert create_finished.is_set()
        assert await asyncio.to_thread(contender_acquired.wait, 10)
    finally:
        allow_create.set()
        release_contender.set()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        if contender is not None:
            await contender


@pytest.mark.anyio
@pytest.mark.parametrize("blocked_step", ["create", "register"])
async def test_discover_or_create_with_lock_async_cancellation_drains_create_lifecycle_steps(
    blocked_step,
    tmp_path,
    monkeypatch,
):
    """Create/register workers must settle before cancellation releases the flock."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._discover_or_create_with_lock_async = aio_mod.AioSandboxProvider._discover_or_create_with_lock_async.__get__(
        provider,
        aio_mod.AioSandboxProvider,
    )
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()
    provider._config = {"command_timeout": 600.0, "idle_timeout": 600, "replicas": 3}

    step_started = threading.Event()
    allow_step = threading.Event()
    step_finished = threading.Event()
    register_called = threading.Event()
    contender_acquired = threading.Event()
    release_contender = threading.Event()
    cross_process_lock = threading.Lock()

    info = aio_mod.SandboxInfo(
        sandbox_id="sandbox-cancel-lifecycle",
        sandbox_url="http://sandbox",
    )

    def create(*_args, **_kwargs):
        if blocked_step == "create":
            step_started.set()
            assert allow_step.wait(timeout=10)
            step_finished.set()
        return info

    def register(*_args, **_kwargs):
        register_called.set()
        if blocked_step == "register":
            step_started.set()
            assert allow_step.wait(timeout=10)
            step_finished.set()
        return info.sandbox_id

    async def ready(*_args, **_kwargs):
        return True

    def contend_for_lock() -> None:
        cross_process_lock.acquire()
        try:
            contender_acquired.set()
            assert release_contender.wait(timeout=10)
        finally:
            cross_process_lock.release()

    provider._backend = SimpleNamespace(
        create=create,
        destroy=MagicMock(),
        discover=MagicMock(return_value=None),
    )
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(provider, "_lark_integration_active", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(provider, "_lark_broker_active", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(provider, "_local_config_mount_exclusion_root", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(provider, "_replica_count", lambda: (3, 0))
    monkeypatch.setattr(provider, "_register_created_sandbox", register)
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready_async", ready)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "_try_lock_file_exclusive", lambda _lock_file: cross_process_lock.acquire(blocking=False))
    monkeypatch.setattr(aio_mod, "_unlock_file", lambda _lock_file: cross_process_lock.release())

    owner = asyncio.create_task(
        provider._discover_or_create_with_lock_async(
            "thread-cancel-lifecycle",
            info.sandbox_id,
            user_id="default",
        )
    )
    contender = None
    try:
        assert await asyncio.to_thread(step_started.wait, 10)
        owner.cancel()
        contender = asyncio.create_task(asyncio.to_thread(contend_for_lock))

        await asyncio.sleep(0.05)
        assert not contender_acquired.is_set()

        allow_step.set()
        with pytest.raises(asyncio.CancelledError):
            await owner

        assert step_finished.is_set()
        assert register_called.is_set()
        assert await asyncio.to_thread(contender_acquired.wait, 10)
    finally:
        allow_step.set()
        release_contender.set()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        if contender is not None:
            await contender


@pytest.mark.anyio
async def test_acquire_async_lock_wait_uses_dedicated_executor(tmp_path, monkeypatch):
    """Per-thread lock waits should not consume the default asyncio.to_thread pool."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)

    async def fail_to_thread(*_args, **_kwargs):
        raise AssertionError("thread-lock acquisition must not use asyncio.to_thread")

    monkeypatch.setattr(aio_mod.asyncio, "to_thread", fail_to_thread)

    async def fake_acquire_internal_async(thread_id: str | None, *, user_id: str) -> str:
        await asyncio.sleep(0)
        return "sandbox-lock-wait"

    monkeypatch.setattr(provider, "_acquire_internal_async", fake_acquire_internal_async)

    thread_id = "thread-lock-wait"
    hold = provider._acquire_serializer.hold(provider._thread_key(thread_id, "default"))
    hold.__enter__()
    try:
        waiter = asyncio.create_task(provider.acquire_async(thread_id, user_id="default"))
        await asyncio.sleep(0.05)
        assert not waiter.done()
    finally:
        hold.__exit__(None, None, None)

    assert await asyncio.wait_for(waiter, timeout=1) == "sandbox-lock-wait"


@pytest.mark.anyio
async def test_acquire_async_cancellation_does_not_leak_thread_lock(tmp_path):
    """Cancelled async lock waiters must not leave the per-thread lock held."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    thread_id = "thread-cancel-lock"
    key = provider._thread_key(thread_id, "default")
    hold = provider._acquire_serializer.hold(key)
    hold.__enter__()

    task = asyncio.create_task(provider.acquire_async(thread_id, user_id="default"))
    await asyncio.sleep(0.05)
    task.cancel()

    try:
        await task
    except asyncio.CancelledError:
        pass

    hold.__exit__(None, None, None)
    deadline = asyncio.get_running_loop().time() + 1
    while asyncio.get_running_loop().time() < deadline:
        if key not in provider._acquire_serializer._table:
            return
        await asyncio.sleep(0.01)

    pytest.fail("provider thread lock was leaked after cancelling acquire_async")


@pytest.mark.anyio
async def test_acquire_async_cancelled_waiter_does_not_block_successor(tmp_path, monkeypatch):
    """A cancelled waiter must not prevent the next live waiter from acquiring."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    async def fake_acquire_internal_async(thread_id: str | None, *, user_id: str) -> str:
        assert thread_id == "thread-successor-lock"
        assert user_id == "default"
        await asyncio.sleep(0)
        return "sandbox-successor"

    monkeypatch.setattr(provider, "_acquire_internal_async", fake_acquire_internal_async)

    thread_id = "thread-successor-lock"
    key = provider._thread_key(thread_id, "default")
    hold = provider._acquire_serializer.hold(key)
    hold.__enter__()

    cancelled_waiter = asyncio.create_task(provider.acquire_async(thread_id, user_id="default"))
    await asyncio.sleep(0.05)
    cancelled_waiter.cancel()
    try:
        await cancelled_waiter
    except asyncio.CancelledError:
        pass

    live_waiter = asyncio.create_task(provider.acquire_async(thread_id, user_id="default"))
    hold.__exit__(None, None, None)

    assert await asyncio.wait_for(live_waiter, timeout=1) == "sandbox-successor"

    deadline = asyncio.get_running_loop().time() + 1
    while asyncio.get_running_loop().time() < deadline:
        if key not in provider._acquire_serializer._table:
            return
        await asyncio.sleep(0.01)

    pytest.fail("provider thread lock was not released after successor acquire_async")


@pytest.mark.anyio
@pytest.mark.parametrize("blocked_step", ["reuse", "reclaim"])
async def test_acquire_async_cancellation_keeps_serializer_until_started_worker_finishes(
    blocked_step,
    tmp_path,
    monkeypatch,
):
    """A cancelled same-key acquire must not overlap an already-started worker."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    first_started = threading.Event()
    allow_first_finish = threading.Event()
    successor_started = threading.Event()
    state_lock = threading.Lock()
    active = 0
    max_active = 0
    calls = 0

    monkeypatch.setattr(provider, "_ensure_skills_projection", lambda _user_id: None)

    def blocked_worker(result):
        nonlocal active, max_active, calls
        with state_lock:
            calls += 1
            call_number = calls
            active += 1
            max_active = max(max_active, active)
        try:
            if call_number == 1:
                first_started.set()
                assert allow_first_finish.wait(timeout=10)
            else:
                successor_started.set()
            return result
        finally:
            with state_lock:
                active -= 1

    def reuse(*_args, **_kwargs):
        if blocked_step == "reuse":
            return blocked_worker("sandbox-reused")
        return None

    def reclaim(*_args, **_kwargs):
        if blocked_step == "reclaim":
            return blocked_worker("sandbox-reclaimed")
        raise AssertionError("warm reclaim should not run after cached reuse succeeds")

    monkeypatch.setattr(provider, "_reuse_in_process_sandbox", reuse)
    monkeypatch.setattr(provider, "_reclaim_warm_pool_sandbox", reclaim)

    owner = asyncio.create_task(provider.acquire_async("thread-owned-worker", user_id="default"))
    successor = None
    try:
        assert await asyncio.to_thread(first_started.wait, 10)
        owner.cancel()
        successor = asyncio.create_task(provider.acquire_async("thread-owned-worker", user_id="default"))

        await asyncio.sleep(0.05)
        assert not successor_started.is_set(), "serializer released while cancelled worker was still running"

        allow_first_finish.set()
        with pytest.raises(asyncio.CancelledError):
            await owner

        assert await asyncio.to_thread(successor_started.wait, 10)
        expected = "sandbox-reused" if blocked_step == "reuse" else "sandbox-reclaimed"
        assert await asyncio.wait_for(successor, timeout=1) == expected
        assert max_active == 1
    finally:
        allow_first_finish.set()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        if successor is not None and not successor.done():
            successor.cancel()
            await asyncio.gather(successor, return_exceptions=True)
        provider.reset()


@pytest.mark.anyio
async def test_acquire_async_cancellation_cancels_queued_reclaim_before_it_runs(tmp_path, monkeypatch):
    """Cancellation must not force a not-yet-started reclaim to run later."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._acquire_worker_executor.shutdown(wait=False, cancel_futures=True)
    provider._acquire_worker_executor = aio_mod.ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix="aio-owned-worker-test",
    )
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    blocker_started = threading.Event()
    allow_blocker = threading.Event()
    reclaim_submitted = threading.Event()
    reclaim_calls = 0

    executor = provider._acquire_worker_executor
    original_submit = executor.submit
    submit_count = 0

    def occupy_lifecycle_executor():
        blocker_started.set()
        assert allow_blocker.wait(timeout=10)

    def reuse(*_args, **_kwargs):
        # We are running on the owned-lifecycle executor. Queue the blocker
        # behind this worker before returning None; with max_workers=1 it starts
        # immediately after reuse returns and before the event loop can submit
        # warm reclaim.
        original_submit(occupy_lifecycle_executor)
        return None

    def reclaim(*_args, **_kwargs):
        nonlocal reclaim_calls
        reclaim_calls += 1
        return "sandbox-reclaimed"

    def tracking_submit(*args, **kwargs):
        nonlocal submit_count
        submit_count += 1
        future = original_submit(*args, **kwargs)
        # Submission 1 runs cached reuse; submission 2 is warm reclaim,
        # now queued behind occupy_lifecycle_executor.
        if submit_count == 2:
            reclaim_submitted.set()
        return future

    monkeypatch.setattr(provider, "_ensure_skills_projection", lambda _user_id: None)
    monkeypatch.setattr(provider, "_reuse_in_process_sandbox", reuse)
    monkeypatch.setattr(provider, "_reclaim_warm_pool_sandbox", reclaim)
    monkeypatch.setattr(executor, "submit", tracking_submit)

    owner = asyncio.create_task(provider.acquire_async("thread-queued-reclaim", user_id="default"))
    try:
        assert await asyncio.to_thread(blocker_started.wait, 10)
        assert await asyncio.to_thread(reclaim_submitted.wait, 10)

        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

        allow_blocker.set()
        await asyncio.sleep(0.05)
        assert reclaim_calls == 0
    finally:
        allow_blocker.set()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        provider._acquire_serializer.close()
        provider._acquire_worker_executor.shutdown(wait=False, cancel_futures=True)


@pytest.mark.anyio
async def test_acquire_async_lock_waiters_do_not_starve_holder_worker(tmp_path, monkeypatch):
    """Lock waiters must not occupy the executor needed by the lock holder."""
    provider = _make_provider(tmp_path)
    provider._acquire_serializer.close()
    provider._acquire_serializer = AcquireSerializer(
        max_workers=2,
        thread_name_prefix="aio-holder-deadlock-test",
    )

    projection_started = threading.Event()
    allow_projection = threading.Event()
    waiter_workers_started = threading.Event()
    count_lock = threading.Lock()
    started_workers = 0
    projection_calls = 0

    executor = provider._acquire_serializer.executor
    original_submit = executor.submit

    def tracking_submit(func, /, *args, **kwargs):
        def tracked():
            nonlocal started_workers
            with count_lock:
                started_workers += 1
                if started_workers >= 3:
                    waiter_workers_started.set()
            return func(*args, **kwargs)

        return original_submit(tracked)

    def ensure_projection(_user_id):
        nonlocal projection_calls
        projection_calls += 1
        if projection_calls == 1:
            projection_started.set()
            assert allow_projection.wait(timeout=10)

    monkeypatch.setattr(executor, "submit", tracking_submit)
    monkeypatch.setattr(provider, "_ensure_skills_projection", ensure_projection)
    monkeypatch.setattr(
        provider,
        "_reuse_in_process_sandbox",
        lambda *_args, **_kwargs: "sandbox-cached",
    )

    owner = asyncio.create_task(provider.acquire_async("thread-holder-deadlock", user_id="default"))
    successors: list[asyncio.Task[str]] = []
    try:
        assert await asyncio.to_thread(projection_started.wait, 10)
        successors = [asyncio.create_task(provider.acquire_async("thread-holder-deadlock", user_id="default")) for _ in range(2)]
        # Submission 1 acquired the holder's key. Submissions 2 and 3 are now
        # both running in the bounded serializer pool, blocked on that same key.
        assert await asyncio.to_thread(waiter_workers_started.wait, 10)

        allow_projection.set()
        assert await asyncio.wait_for(owner, timeout=1) == "sandbox-cached"
        assert await asyncio.wait_for(
            asyncio.gather(*successors),
            timeout=1,
        ) == ["sandbox-cached", "sandbox-cached"]
    finally:
        allow_projection.set()
        if not owner.done():
            owner.cancel()
        for task in successors:
            if not task.done():
                task.cancel()
        await asyncio.gather(owner, *successors, return_exceptions=True)
        provider.reset()


@pytest.mark.anyio
async def test_acquire_internal_async_offloads_cached_reuse_health_check(tmp_path, monkeypatch):
    """Async cached reuse must keep backend health checks off the event loop."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider, _sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-cached-async")
    provider._thread_sandboxes = {("default", "thread-cached-async"): "sandbox-cached-async"}
    provider._backend.is_alive = MagicMock(return_value=True)

    to_thread_calls: list[tuple[object, tuple[object, ...]]] = []

    async def fake_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append((func, args))
        return func(*args, **kwargs)

    monkeypatch.setattr(aio_mod.asyncio, "to_thread", fake_to_thread)

    sandbox_id = await provider._acquire_internal_async("thread-cached-async", user_id="default")

    assert sandbox_id == "sandbox-cached-async"
    assert to_thread_calls == [
        (provider._ensure_skills_projection, ("default",)),
    ]


def test_remote_backend_create_forwards_effective_user_id(monkeypatch):
    """Provisioner mode must receive user_id so PVC subPath matches user isolation."""
    remote_mod = importlib.import_module("deerflow.community.aio_sandbox.remote_backend")
    backend = remote_mod.RemoteSandboxBackend("http://provisioner:8002")
    token = set_current_user(SimpleNamespace(id="user-7"))
    posted: dict = {}

    class _Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"sandbox_url": "http://sandbox.local"}

    def _post(url, json, timeout, headers=None, **_kwargs):  # noqa: A002 - mirrors requests.post kwarg
        posted.update({"url": url, "json": json, "timeout": timeout})
        return _Response()

    monkeypatch.setattr(remote_mod.requests, "post", _post)
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda _user_id: True)

    try:
        backend.create("thread-42", "sandbox-42")
    finally:
        reset_current_user(token)

    assert posted["url"] == "http://provisioner:8002/api/sandboxes"
    assert posted["json"] == {
        "sandbox_id": "sandbox-42",
        "thread_id": "thread-42",
        "user_id": "user-7",
        "include_legacy_skills": True,
        "skills_container_path": "/mnt/skills",
        "provision_lark_cli_runtime": False,
        "provision_lark_cli_broker": False,
    }


def test_remote_backend_create_prefers_explicit_user_id(monkeypatch):
    """Provisioner mode must not fall back to the ambient default for channel runs."""
    remote_mod = importlib.import_module("deerflow.community.aio_sandbox.remote_backend")
    backend = remote_mod.RemoteSandboxBackend("http://provisioner:8002")
    posted: dict = {}

    class _Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"sandbox_url": "http://sandbox.local"}

    def _post(url, json, timeout, headers=None, **_kwargs):  # noqa: A002 - mirrors requests.post kwarg
        posted.update({"url": url, "json": json, "timeout": timeout})
        return _Response()

    monkeypatch.setattr(remote_mod.requests, "post", _post)
    monkeypatch.setattr(remote_mod, "get_effective_user_id", lambda: "default")
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda _user_id: False)

    backend.create("thread-42", "sandbox-42", user_id="ou-user")

    assert posted["json"]["user_id"] == "ou-user"
    assert posted["json"]["include_legacy_skills"] is False


def test_remote_backend_forwards_shell_capacity_to_provisioner(monkeypatch):
    remote_mod = importlib.import_module("deerflow.community.aio_sandbox.remote_backend")
    backend = remote_mod.RemoteSandboxBackend(
        "http://provisioner:8002",
        max_shell_sessions=13,
    )
    posted: dict = {}

    class _Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"sandbox_url": "http://sandbox.local", "max_shell_sessions": 13}

    def _post(url, json, timeout, headers=None, **_kwargs):  # noqa: A002 - mirrors requests.post kwarg
        posted.update({"url": url, "json": json, "timeout": timeout})
        return _Response()

    monkeypatch.setattr(remote_mod.requests, "post", _post)
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda _user_id: False)

    backend.create("thread-42", "sandbox-42", user_id="user-7")

    assert posted["json"]["max_shell_sessions"] == 13


def test_create_sandbox_requests_runtime_when_lark_installed(tmp_path, monkeypatch):
    """The provider must request lark-cli runtime provisioning when Lark is installed."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config = {"command_timeout": 600.0, "replicas": 3}
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    captured: dict = {}

    def _create(thread_id, sandbox_id, *, extra_mounts=None, user_id=None, provision_lark_cli_runtime=False, provision_lark_cli_broker=False):
        captured["provision_lark_cli_runtime"] = provision_lark_cli_runtime
        captured["provision_lark_cli_broker"] = provision_lark_cli_broker
        return aio_mod.SandboxInfo(sandbox_id=sandbox_id, sandbox_url="http://sandbox")

    provider._backend = SimpleNamespace(create=_create, destroy=MagicMock(), discover=MagicMock(return_value=None))
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_a, **_k: [])
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_integration_active", staticmethod(lambda user_id=None: True))
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_broker_active", staticmethod(lambda user_id=None: False))
    monkeypatch.setattr(provider, "_register_created_sandbox", lambda *a, **k: "sandbox-lark")

    provider._create_sandbox("thread-lark", "sandbox-lark", user_id="alice")
    assert captured["provision_lark_cli_runtime"] is True
    assert captured["provision_lark_cli_broker"] is False


def test_create_sandbox_requests_broker_when_active(tmp_path, monkeypatch):
    """Broker mode (Pattern B) is requested when the provisioner reports it."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config = {"command_timeout": 600.0, "replicas": 3}
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    captured: dict = {}

    def _create(thread_id, sandbox_id, *, extra_mounts=None, user_id=None, provision_lark_cli_runtime=False, provision_lark_cli_broker=False):
        captured["provision_lark_cli_runtime"] = provision_lark_cli_runtime
        captured["provision_lark_cli_broker"] = provision_lark_cli_broker
        return aio_mod.SandboxInfo(sandbox_id=sandbox_id, sandbox_url="http://sandbox")

    provider._backend = SimpleNamespace(create=_create, destroy=MagicMock(), discover=MagicMock(return_value=None))
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_a, **_k: [])
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_integration_active", staticmethod(lambda user_id=None: True))
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_broker_active", staticmethod(lambda user_id=None: True))
    monkeypatch.setattr(provider, "_register_created_sandbox", lambda *a, **k: "sandbox-broker")

    provider._create_sandbox("thread-broker", "sandbox-broker", user_id="alice")
    assert captured["provision_lark_cli_runtime"] is True
    assert captured["provision_lark_cli_broker"] is True


def test_create_sandbox_skips_runtime_when_lark_absent(tmp_path, monkeypatch):
    """No runtime provisioning request when the Lark skill pack is not installed."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config = {"command_timeout": 600.0, "replicas": 3}
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    captured: dict = {}

    def _create(thread_id, sandbox_id, *, extra_mounts=None, user_id=None, provision_lark_cli_runtime=False, provision_lark_cli_broker=False):
        captured["provision_lark_cli_runtime"] = provision_lark_cli_runtime
        captured["provision_lark_cli_broker"] = provision_lark_cli_broker
        return aio_mod.SandboxInfo(sandbox_id=sandbox_id, sandbox_url="http://sandbox")

    provider._backend = SimpleNamespace(create=_create, destroy=MagicMock(), discover=MagicMock(return_value=None))
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_a, **_k: [])
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_integration_active", staticmethod(lambda user_id=None: False))
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_broker_active", staticmethod(lambda user_id=None: False))
    monkeypatch.setattr(provider, "_register_created_sandbox", lambda *a, **k: "sandbox-nolark")

    provider._create_sandbox("thread-nolark", "sandbox-nolark", user_id="alice")
    assert captured["provision_lark_cli_runtime"] is False
    assert captured["provision_lark_cli_broker"] is False


def test_create_sandbox_uses_startup_lark_broker_settings_after_config_reload(tmp_path, monkeypatch):
    """A config reload must not make a local-startup provider probe a newly configured endpoint."""
    from deerflow.config import app_config as app_config_mod
    from deerflow.integrations import lark_cli

    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config = {
        "command_timeout": 600.0,
        "replicas": 3,
        "provisioner_url": "",
        "provisioner_api_key": "",
    }
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._lock = aio_mod.threading.Lock()

    reloaded_config = SimpleNamespace(
        sandbox=SimpleNamespace(
            use="aio",
            provisioner_url="http://provisioner:8002",
            provisioner_api_key="",
        )
    )
    monkeypatch.setattr(app_config_mod, "get_app_config", lambda: reloaded_config)
    monkeypatch.setattr(lark_cli.sandbox_lark_broker_active, "_cache", {}, raising=False)
    lark_cli._LARK_BROKER_MODE_PROBES.clear()

    def _must_not_probe(*_args, **_kwargs):
        raise AssertionError("local-startup provider must not probe a reloaded provisioner")

    monkeypatch.setattr(lark_cli, "_probe_provisioner_capabilities", _must_not_probe)

    created: list[tuple[str, bool]] = []

    def _create(thread_id, sandbox_id, *, extra_mounts=None, user_id=None, provision_lark_cli_runtime=False, provision_lark_cli_broker=False):
        created.append((thread_id, provision_lark_cli_broker))
        return aio_mod.SandboxInfo(sandbox_id=sandbox_id, sandbox_url="http://sandbox")

    provider._backend = SimpleNamespace(create=_create, destroy=MagicMock(), discover=MagicMock(return_value=None))
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda *_a, **_k: True)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_a, **_k: [])
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_integration_active", staticmethod(lambda user_id=None: True))
    monkeypatch.setattr(provider, "_register_created_sandbox", lambda *a, **k: a[1] if len(a) > 1 else k["sandbox_id"])

    provider._create_sandbox("thread-lark-reload-1", "sandbox-lark-reload-1", user_id="alice")
    provider._create_sandbox("thread-lark-reload-2", "sandbox-lark-reload-2", user_id="alice")

    assert created == [("thread-lark-reload-1", False), ("thread-lark-reload-2", False)]


def test_lark_broker_active_uses_startup_remote_settings_after_config_reload(tmp_path, monkeypatch):
    """A remote-startup provider must keep probing its startup provisioner after reload."""
    from deerflow.config import app_config as app_config_mod
    from deerflow.integrations import lark_cli

    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config = {
        "command_timeout": 600.0,
        "provisioner_url": "http://startup-provisioner:8002",
        "provisioner_api_key": "startup-key",
    }
    reloaded_config = SimpleNamespace(
        sandbox=SimpleNamespace(
            use="aio",
            provisioner_url="http://reloaded-provisioner:8002",
            provisioner_api_key="reloaded-key",
        )
    )
    monkeypatch.setattr(app_config_mod, "get_app_config", lambda: reloaded_config)
    monkeypatch.setattr(lark_cli.sandbox_lark_broker_active, "_cache", {}, raising=False)
    lark_cli._LARK_BROKER_MODE_PROBES.clear()
    probed: list[tuple[str, str]] = []

    def _probe(config, *, timeout=5.0):
        probed.append(
            (
                lark_cli._sandbox_config_value(config, "provisioner_url"),
                lark_cli._sandbox_config_value(config, "provisioner_api_key"),
            )
        )
        return {"lark_cli_init_image": True, "lark_cli_broker_image": True}

    monkeypatch.setattr(lark_cli, "_probe_provisioner_capabilities", _probe)
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_integration_active", staticmethod(lambda user_id=None: True))

    assert provider._lark_broker_active("alice") is True
    assert probed == [("http://startup-provisioner:8002", "startup-key")]


def test_lark_broker_active_uses_remote_backend_credentials_and_observed_mode(tmp_path, monkeypatch):
    """Backend-only credentials and attested observed mode reach the broker policy."""
    from deerflow.integrations import lark_cli

    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._config = {
        "command_timeout": 600.0,
        "provisioner_url": "",
        "provisioner_api_key": "",
    }
    provider._backend = aio_mod.RemoteSandboxBackend("http://provisioner:8002/", api_key=" backend-key ")
    captured: dict[str, object] = {}

    def _fake_broker_active(config, *, observed_mode=None):
        captured["url"] = lark_cli._sandbox_config_value(config, "provisioner_url")
        captured["api_key"] = lark_cli._sandbox_config_value(config, "provisioner_api_key")
        captured["observed_mode"] = observed_mode
        return True

    monkeypatch.setattr(lark_cli, "sandbox_lark_broker_active", _fake_broker_active)
    monkeypatch.setattr(provider, "_lark_integration_active", lambda user_id=None: True)

    assert provider._lark_broker_active("alice", observed_mode=True) is True
    assert captured == {
        "url": "http://provisioner:8002",
        "api_key": "backend-key",
        "observed_mode": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("async_create", [False, True])
async def test_unknown_broker_probe_stops_creation_before_mounts(tmp_path, monkeypatch, async_create):
    from deerflow.integrations import lark_cli

    provider, _, provider_mod = _make_provider_with_active_sandbox(tmp_path, "sandbox-probe")
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [("credentials", "/mnt/integrations/lark-cli/config", True)])
    monkeypatch.setattr(provider_mod.AioSandboxProvider, "_lark_integration_active", staticmethod(lambda *_args: True))
    monkeypatch.setattr(lark_cli, "sandbox_lark_broker_active", MagicMock(side_effect=RuntimeError("Provisioner capability is unknown")))
    provider._backend.create = MagicMock()

    with pytest.raises(RuntimeError, match="capability is unknown"):
        if async_create:
            await provider._create_sandbox_async("thread", "sandbox", user_id="alice")
        else:
            await asyncio.to_thread(provider._create_sandbox, "thread", "sandbox", user_id="alice")
    provider._backend.create.assert_not_called()
    provider.reset()


# ── Sandbox client teardown (#2872) ──────────────────────────────────────────


def _make_provider_with_active_sandbox(tmp_path, sandbox_id: str):
    """Build a provider with one active sandbox suitable for release/destroy/shutdown tests."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = aio_mod.threading.Lock()
    provider._warm_pool = {}
    provider._sandbox_infos = {
        sandbox_id: aio_mod.SandboxInfo(sandbox_id=sandbox_id, sandbox_url="http://sandbox-host"),
    }
    provider._thread_sandboxes = {}
    provider._last_activity = {sandbox_id: time.monotonic()}
    provider._local_teardown = set()
    provider._acquire_epoch = {}
    provider._acquire_epoch_counter = 0
    provider._acquire_inflight = {}
    provider._shutdown_called = False
    provider._idle_checker_thread = None
    provider._backend = SimpleNamespace(destroy=MagicMock(), complete_absent_teardown=MagicMock(), retire_replaced_instance=MagicMock())

    sandbox = MagicMock()
    sandbox.id = sandbox_id
    sandbox.close = MagicMock()
    sandbox.requires_container_recycle = False
    provider._sandboxes = {sandbox_id: sandbox}
    return provider, sandbox, aio_mod


@pytest.fixture()
def failure_recovery_lifecycle(tmp_path, monkeypatch):
    """Keep server-side shell state while release/reclaim replaces SDK clients."""
    from deerflow.community.aio_sandbox import aio_sandbox as sandbox_mod

    provider, _, provider_mod = _make_provider_with_active_sandbox(tmp_path, "sandbox-failure-recovery")
    provider._backend.complete_absent_teardown = MagicMock()
    info = provider._sandbox_infos["sandbox-failure-recovery"]
    info.sandbox_url = "https://sandbox.example.test"
    info.container_id = "container-generation-1"
    shell = MagicMock(spec=["exec_command", "create_session", "cleanup_session"])
    shell.exec_command.return_value = SimpleNamespace(data=SimpleNamespace(output="next-turn", exit_code=0, status="completed"))
    shell.create_session.side_effect = lambda id, **_kwargs: SimpleNamespace(data=SimpleNamespace(session_id=id))
    monkeypatch.setattr(sandbox_mod, "AioSandboxClient", lambda **_kwargs: SimpleNamespace(shell=shell, close=MagicMock()))
    sandbox = sandbox_mod.AioSandbox(id=info.sandbox_id, base_url=info.sandbox_url)
    sandbox.lark_cli_broker = info.lark_cli_broker
    provider._sandboxes[info.sandbox_id] = sandbox
    provider._thread_sandboxes[("alice", "thread-failure-recovery")] = info.sandbox_id
    provider._active_sandbox_identity[info.sandbox_id] = ("alice", "thread-failure-recovery")
    monkeypatch.setattr(provider, "_check_tracked_sandbox_alive", lambda *_args: True)
    monkeypatch.setattr(provider, "_ensure_skills_projection", lambda *_args: None)
    monkeypatch.setattr(provider, "_thread_skill_projection_active", lambda *_args: False)
    monkeypatch.setattr(provider, "_sandbox_id_for_thread", lambda *_args: info.sandbox_id)
    monkeypatch.setattr(provider_mod, "get_paths", lambda: Paths(base_dir=tmp_path / "state"))

    try:
        yield provider, sandbox, shell, info
    finally:
        for active_sandbox in list(provider._sandboxes.values()):
            active_sandbox.close()
        sandbox.close()
        provider.reset()
        provider._ownership.close()


@pytest.fixture
def cold_pod(failure_recovery_lifecycle, monkeypatch):
    """A different thread is discovering a remote Pod for the first time."""
    import requests
    from agent_sandbox import Sandbox as SdkClient

    from deerflow.community.aio_sandbox import aio_sandbox
    from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend
    from deerflow.config.app_config import AppConfig, pop_current_app_config, push_current_app_config
    from deerflow.sandbox import tools

    provider, _, _, _ = failure_recovery_lifecycle
    provider._backend = RemoteSandboxBackend("http://provisioner.test", api_key="control-only")
    sid = "cold-pod"
    monkeypatch.setattr(tools, "get_sandbox_provider", lambda: provider)
    monkeypatch.setattr(provider, "_sandbox_id_for_thread", lambda *_args: sid)
    monkeypatch.setattr(provider, "_lark_integration_active", lambda *_args: False)
    pod = dict(sandbox_id=sid, sandbox_url="http://sandbox.test", status="Running", container_id="a", service_pod_uid="a", pod_ready=True, sandbox_crash_looping=False, lark_cli_broker=False)
    state = SimpleNamespace(provider=provider, pod=pod, endpoint=200, probes=[], after_probe={}, sdk_requests=[], sdk_status=200)

    def sdk_client(**kwargs):
        generation = pod["container_id"]
        direct = kwargs.pop("httpx_client", None)
        if direct is not None:
            direct.close()

        def serve(request):
            state.sdk_requests.append((generation, request.method, request.url.path))
            assert "X-API-Key" not in request.headers
            return httpx.Response(state.sdk_status, content=b"downloaded")

        client = httpx.Client(transport=httpx.MockTransport(serve))
        return SdkClient(**kwargs, httpx_client=client)

    monkeypatch.setattr(aio_sandbox, "AioSandboxClient", sdk_client)

    def get(url, **kwargs):
        assert url == f"http://provisioner.test/api/sandboxes/{sid}"
        assert kwargs["headers"] == {"X-API-Key": "control-only"}
        return SimpleNamespace(status_code=200, json=lambda: dict(pod))

    def probe(session, url, **kwargs):
        assert url == state.pod["sandbox_url"] + "/v1/sandbox"
        assert kwargs["allow_redirects"] is False
        assert "X-API-Key" not in kwargs["headers"]
        state.probes.append(pod["container_id"])
        pod.update(state.after_probe)
        return SimpleNamespace(status_code=state.endpoint)

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests.Session, "get", probe)
    monkeypatch.setattr(requests, "post", lambda *a, **kw: pytest.fail("unexpected creation"))
    monkeypatch.setattr(requests, "delete", lambda *a, **kw: pytest.fail("unexpected deletion"))

    # Keep the real authorization scope independent of the operator's sandbox policy.
    push_current_app_config(AppConfig(sandbox=SandboxConfig(use="deerflow.community.aio_sandbox:AioSandboxProvider")))
    try:
        yield state
    finally:
        pop_current_app_config()


def test_cold_discovery_cannot_use_a_wildcard_quarantine_to_delete_a_pod(cold_pod, monkeypatch):
    import requests

    from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo

    sid = cold_pod.pod["sandbox_id"]
    cold_pod.provider._quarantine_store().mark(SandboxInfo(sid, ""))
    monkeypatch.setattr(requests, "get", lambda *a, **kw: SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"sandbox_id": sid, "exists": True, "container_id": "b"}))

    with pytest.raises(SandboxRecoveryDeferredError):
        cold_pod.provider.acquire("new-thread", user_id="test-user-autouse")
    assert cold_pod.provider.get(sid) is None


@pytest.mark.parametrize("changed", [False, True], ids=["failed-pod", "successor"])
def test_cold_recovery_targets_only_the_failed_generation(cold_pod, monkeypatch, changed):
    import requests

    state = cold_pod
    sid = state.pod["sandbox_id"]
    state.pod.update(status="Failed", pod_ready=False)
    status_read = requests.get
    deleted = []

    def get(url, **kwargs):
        if url.endswith("/presence"):
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"sandbox_id": sid, "exists": not deleted, "container_id": None if deleted else "a"})
        if deleted:
            return SimpleNamespace(status_code=404)
        if changed and state.pod["status"] == "Failed":
            snapshot = status_read(url, **kwargs).json()
            state.pod.update(container_id="b", service_pod_uid="b", status="Running", pod_ready=True)
            return SimpleNamespace(status_code=200, json=lambda: snapshot)
        return status_read(url, **kwargs)

    def delete(url, **kwargs):
        assert url.endswith(f"/{sid}/recovery")
        assert kwargs["params"] == {"pod_uid": "a"}
        assert state.provider._ownership.owner(sid) == state.provider._owner_id
        deleted.append("a")
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None)

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "delete", delete)
    if changed:
        assert state.provider.acquire("new-thread", user_id="test-user-autouse") == sid
        assert deleted == []
        assert state.probes == ["b"]
    else:
        # Stop at the first authorized create, after absence was confirmed.
        monkeypatch.setattr(state.provider, "_get_extra_mounts", lambda *a, **kw: [])
        monkeypatch.setattr("deerflow.community.aio_sandbox.remote_backend.user_should_see_legacy_skills", lambda *_: False)
        monkeypatch.setattr(requests, "post", MagicMock(side_effect=requests.ConnectionError("offline create")))
        with pytest.raises(RuntimeError, match="offline create"):
            state.provider.acquire("new-thread", user_id="test-user-autouse")
        assert deleted == ["a"]
        assert state.provider.get(sid) is None


@pytest.mark.parametrize("fence_successor", [False, True])
def test_cold_recovery_verifies_a_successor_that_appears_during_deletion(cold_pod, monkeypatch, fence_successor):
    import requests

    from deerflow.community.aio_sandbox import remote_backend

    state = cold_pod
    sid = state.pod["sandbox_id"]
    state.pod.update(status="Failed", pod_ready=False)
    original_get = requests.get
    deleted = []
    sleeps = []
    clock = iter(range(100))
    monkeypatch.setattr(remote_backend, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=sleeps.append))

    def get(url, **kwargs):
        if url.endswith("/presence"):
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"sandbox_id": sid, "exists": True, "container_id": state.pod["container_id"]})
        return original_get(url, **kwargs)

    def delete(url, **kwargs):
        assert url.endswith("/recovery")
        assert kwargs["params"] == {"pod_uid": "a"}
        deleted.append("a")
        state.pod.update(container_id="b", service_pod_uid="b", status="Running", pod_ready=True)
        if fence_successor:
            from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo

            state.provider._quarantine_store().mark(SandboxInfo(sid, "", container_id="b"))
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None)

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "delete", delete)

    if fence_successor:
        from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo

        with pytest.raises(SandboxRecoveryDeferredError):
            state.provider.acquire("new-thread", user_id="test-user-autouse")
        assert state.provider._quarantine_store().contains_generation(SandboxInfo(sid, "", container_id="b"))
        assert state.probes == []
    else:
        assert state.provider.acquire("new-thread", user_id="test-user-autouse") == sid
        assert state.probes == ["b"]
    assert deleted == ["a"]
    assert sleeps == []
    assert state.sdk_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True], ids=["direct", "lease"])
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("case", ["healthy", "Terminating", "Pending", "Failed", "unready", "unreachable", "successor", "changed-readiness", "changed-address", "changed-broker", "probe-redirect", "Succeeded", "crash-loop"])
async def test_first_tool_requires_a_serving_pod(cold_pod, managed, asynchronous, case):
    from deerflow.sandbox import tools
    from deerflow.sandbox.lease import ensure_sandbox_lease_owner

    state = cold_pod
    state.provider._config["auto_restart"] = False
    context = {"thread_id": "new-thread", "user_id": "test-user-autouse"}
    if managed:
        ensure_sandbox_lease_owner(context)
    runtime = SimpleNamespace(state={}, context=context, config={"configurable": dict(context)})
    if case == "unready":
        state.pod["pod_ready"] = False
    elif case == "unreachable":
        state.endpoint = 503
    elif case == "successor":
        state.after_probe.update(container_id="b", service_pod_uid="b")
    elif case == "changed-readiness":
        state.after_probe["pod_ready"] = False
    elif case == "changed-address":
        state.after_probe["sandbox_url"] = "http://other.test"
    elif case == "changed-broker":
        state.after_probe["lark_cli_broker"] = True
    elif case == "probe-redirect":
        state.endpoint = 302
    elif case == "crash-loop":
        state.pod["sandbox_crash_looping"] = True
    elif case != "healthy":
        state.pod["status"] = case

    async def first_tool():
        if asynchronous:
            return await tools.ensure_sandbox_initialized_async(runtime)
        return await asyncio.to_thread(tools.ensure_sandbox_initialized, runtime)

    async with tools.sandbox_authorization_scope_async(runtime):
        if case == "healthy":
            client = await first_tool()
            assert client is not None and client is state.provider.get("cold-pod")
        else:
            with pytest.raises(SandboxRecoveryDeferredError):
                await first_tool()
            assert state.provider.get("cold-pod") is None
            assert state.provider._ownership.owner("cold-pod") is None
        assert state.probes == (["a"] if case in ("healthy", "unreachable", "successor", "changed-readiness", "changed-address", "changed-broker", "probe-redirect") else [])
        if case == "successor":
            assert await first_tool() is state.provider.get("cold-pod")
            assert state.probes == ["a", "b"]
        assert state.sdk_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("managed", [False, True], ids=["direct", "lease"])
async def test_cold_tools_wait_for_successor_after_service_disappears_and_returns(cold_pod, monkeypatch, provisioner_module, asynchronous, managed):
    import requests

    from deerflow.sandbox import tools
    from deerflow.sandbox.lease import ensure_sandbox_lease_owner

    state = cold_pod
    state.provider._config["auto_restart"] = False
    context = {"thread_id": "new-thread", "user_id": "test-user-autouse"}
    if managed:
        ensure_sandbox_lease_owner(context)
    runtime = SimpleNamespace(state={}, context=context, config={"configurable": dict(context)})
    sid = state.pod["sandbox_id"]
    state.pod.update(status="Terminating", sandbox_url="http://sandbox.test:8080")
    mod = provisioner_module
    monkeypatch.setattr(mod, "NODE_HOST", "sandbox.test")
    monkeypatch.setattr(mod, "SANDBOX_SERVICE_TYPE", "NodePort")
    service_present = False
    event_loop_thread = threading.get_ident()

    def read_service(*args):
        assert threading.get_ident() != event_loop_thread
        if not service_present:
            raise mod.ApiException(status=404)
        service = mod._build_service(sid, pod_uid=state.pod["container_id"])
        service.spec.ports[0].node_port = 8080
        return service

    def read_pod(*args):
        assert threading.get_ident() != event_loop_thread
        return SimpleNamespace(
            metadata=SimpleNamespace(uid=state.pod["container_id"], deletion_timestamp="now" if state.pod["status"] == "Terminating" else None, labels={"sandbox-id": sid}),
            spec=SimpleNamespace(containers=[SimpleNamespace(name="sandbox")], init_containers=[]),
            status=SimpleNamespace(
                phase="Running" if state.pod["status"] == "Terminating" else state.pod["status"],
                conditions=[SimpleNamespace(type="Ready", status="True")],
                container_statuses=[SimpleNamespace(name="sandbox", ready=True)],
            ),
        )

    monkeypatch.setattr(mod, "core_v1", SimpleNamespace(read_namespaced_service=read_service, read_namespaced_pod=read_pod))

    def get(url, **kwargs):
        try:
            result = mod.sandbox_presence(sid) if url.endswith("/presence") else mod.get_sandbox(sid)
            response = requests.Response()
            response.status_code = 200
            response._content = json.dumps(result.model_dump()).encode()
        except mod.HTTPException as exc:
            response = requests.Response()
            response.status_code = exc.status_code
            response._content = b"{}"
        return response

    monkeypatch.setattr(requests, "get", get)

    async def acquire():
        if asynchronous:
            return await tools.ensure_sandbox_initialized_async(runtime)
        return await asyncio.to_thread(tools.ensure_sandbox_initialized, runtime)

    async with tools.sandbox_authorization_scope_async(runtime):
        with pytest.raises(SandboxRecoveryDeferredError):
            await acquire()
        service_present = True
        with pytest.raises(SandboxRecoveryDeferredError):
            await acquire()
        state.pod.update(container_id="b", service_pod_uid="b", status="Pending")
        with pytest.raises(SandboxRecoveryDeferredError):
            await acquire()
        assert state.sdk_requests == []
        assert state.provider.get(sid) is None

        state.pod["status"] = "Running"
        client = await acquire()
        assert client is not None and client is state.provider.get(sid)
        assert state.probes == ["b"]
        assert await asyncio.to_thread(client.download_file, "/mnt/user-data/outputs/result.txt") == b"downloaded"
        assert state.sdk_requests == [("b", "GET", "/v1/file/download")]

        state.sdk_status = 503
        with pytest.raises(OSError):
            await asyncio.to_thread(client.download_file, "/mnt/user-data/outputs/result.txt")
        assert len(state.sdk_requests) == 2
        await acquire()
        assert len(state.sdk_requests) == 2


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(
            "read_timeout",
            id="transport-timeout",
        ),
        pytest.param(
            "no_change_timeout",
            id="no-change-timeout",
        ),
        pytest.param("hard_timeout", id="confirmed-termination-stays-warm"),
        pytest.param("completed", id="completed-command-stays-warm"),
    ],
)
def test_default_shell_outcome_release_reclaim_preserves_isolation(failure_recovery_lifecycle, outcome):
    """A new client must not revive a fenced implicit session in the same container."""
    provider, sandbox, shell, info = failure_recovery_lifecycle
    ambiguous = outcome in ("read_timeout", "no_change_timeout")
    if outcome == "read_timeout":
        first_response = httpx.ReadTimeout("command response timed out")
    else:
        first_exit_code = {"no_change_timeout": None, "hard_timeout": 124, "completed": 0}[outcome]
        first_response = SimpleNamespace(data=SimpleNamespace(output="first-turn", exit_code=first_exit_code, status=outcome))
    shell.exec_command.side_effect = [first_response, shell.exec_command.return_value]

    first_output = sandbox.execute_command("first-command")
    assert shell.exec_command.call_count == 1, "an ambiguous command must not be replayed"
    assert shell.exec_command.call_args.kwargs.get("id") is None
    if ambiguous:
        assert "outcome is unknown" in first_output.lower()
    elif outcome == "hard_timeout":
        assert "Exit Code: 124" in first_output

    provider.release(info.sandbox_id)
    reclaimed_id = provider._reclaim_warm_pool_sandbox("thread-failure-recovery", info.sandbox_id, user_id="alice")
    if reclaimed_id is not None:
        next_sandbox = provider.get(reclaimed_id)
        assert next_sandbox is not sandbox
        assert next_sandbox.execute_command("next-command") == "next-turn"

    implicit_commands = [call.kwargs["command"] for call in shell.exec_command.call_args_list if call.kwargs.get("id") is None]
    if ambiguous:
        # Either recycle the container or preserve the fence and use a new
        # explicit session. Re-entering the old implicit shell is unsafe.
        assert implicit_commands == ["first-command"], "release/reclaim must not erase the implicit-session fence"
    else:
        assert reclaimed_id == info.sandbox_id
        assert implicit_commands == ["first-command", "next-command"]
        provider._backend.destroy.assert_not_called()


def test_failed_dirty_release_cannot_readopt_same_container(failure_recovery_lifecycle):
    """A failed stop must not make the same server generation safe to acquire."""
    provider, sandbox, shell, info = failure_recovery_lifecycle
    shell.exec_command.side_effect = httpx.ReadTimeout("command response timed out")
    assert "outcome is unknown" in sandbox.execute_command("first-command").lower()
    shell.create_session.side_effect = httpx.ReadTimeout("recovery create response timed out")
    assert "session creation outcome is unknown" in sandbox.execute_command("recovery-command")
    assert sandbox.requires_container_recycle is True
    provider._backend.destroy.side_effect = RuntimeError("container stop failed")
    provider._backend.discover = MagicMock(return_value=info)
    provider._backend.create = MagicMock(side_effect=AssertionError("the quarantined generation is still running"))

    provider.release(info.sandbox_id)
    provider._backend.destroy.assert_called_once_with(info)
    assert info.sandbox_id not in provider._warm_pool

    try:
        acquired_id = provider.acquire("thread-failure-recovery", user_id="alice")
    except RuntimeError as error:
        # Unrelated acquire failures must not masquerade as a quarantine fix.
        message = str(error).lower()
        assert any(reason in message for reason in ("quarantin", "recycl", "incompatible provisioning policy"))
        return

    assert acquired_id != info.sandbox_id, "a failed destroy must not permit discovery to clear the same container's quarantine"


def test_quarantined_generation_stays_fenced_after_provider_restart(failure_recovery_lifecycle, tmp_path):
    provider, sandbox, shell, info = failure_recovery_lifecycle
    shell.exec_command.side_effect = httpx.ReadTimeout("command response timed out")
    sandbox.execute_command("uncertain-command")
    provider._backend.destroy.side_effect = RuntimeError("stop failed")
    provider.release(info.sandbox_id)

    restarted, old_client, _ = _make_provider_with_active_sandbox(tmp_path, info.sandbox_id)
    restarted._sandboxes.clear()
    restarted._sandbox_infos.clear()
    old_client.close()
    restarted._ensure_skills_projection = lambda *_args: None
    restarted._thread_skill_projection_active = lambda *_args: False
    restarted._sandbox_id_for_thread = lambda *_args: info.sandbox_id
    # Fresh metadata intentionally drops all in-memory flags, as discovery does.
    restarted._backend.discover = MagicMock(return_value=type(info).from_dict(info.to_dict()))
    restarted._backend.destroy.side_effect = RuntimeError("stop still failing")
    restarted._backend.create = MagicMock(side_effect=AssertionError("old generation is still running"))
    try:
        with pytest.raises(RuntimeError, match="incompatible provisioning policy"):
            restarted.acquire("thread-failure-recovery", user_id="alice")

        restarted._backend.discover.return_value = type(info)(info.sandbox_id, info.sandbox_url, container_id="container-generation-2")
        assert restarted.acquire("thread-failure-recovery", user_id="alice") == info.sandbox_id
        assert restarted._sandbox_infos[info.sandbox_id].container_id == "container-generation-2"
        restarted._backend.create.assert_not_called()
    finally:
        for active in restarted._sandboxes.values():
            active.close()
        restarted.reset()


def test_failed_quarantine_write_keeps_dirty_container_tracked(failure_recovery_lifecycle, monkeypatch):
    from pathlib import Path

    provider, sandbox, shell, info = failure_recovery_lifecycle
    shell.exec_command.side_effect = httpx.ReadTimeout("command response timed out")
    sandbox.execute_command("uncertain-command")
    original_open = Path.open
    with monkeypatch.context() as patcher:
        patcher.setattr(Path, "open", MagicMock(side_effect=PermissionError("quarantine unavailable")))
        provider.release(info.sandbox_id)
        provider._backend.destroy.assert_not_called()
        assert provider.get(info.sandbox_id) is sandbox
        with pytest.raises(PermissionError):
            provider.destroy(info.sandbox_id)
        assert provider.get(info.sandbox_id) is sandbox
    assert Path.open is original_open
    provider._backend.destroy.side_effect = RuntimeError("stop failed")
    with pytest.raises(RuntimeError, match="stop failed"):
        provider.destroy(info.sandbox_id)
    assert provider._quarantine_store().contains(info)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True])
@pytest.mark.parametrize("new_generation", [None, "replacement-generation"])
async def test_unknown_generation_can_be_replaced_after_confirmed_absence(failure_recovery_lifecycle, monkeypatch, async_acquire, new_generation):
    provider, sandbox, shell, info = failure_recovery_lifecycle
    info.container_id = None  # Apple Container discovery / older provisioner.
    shell.exec_command.side_effect = httpx.ReadTimeout("command response timed out")
    sandbox.execute_command("uncertain-command")
    provider.release(info.sandbox_id)
    assert provider._quarantine_store().contains(info)
    fresh = type(info)(info.sandbox_id, info.sandbox_url, container_id=new_generation)
    provider._backend.discover = MagicMock(return_value=None)
    provider._backend.create = MagicMock(return_value=fresh)

    def confirm_absence(_sandbox_id):
        assert provider._ownership.owner(info.sandbox_id) == provider._owner_id
        assert info.sandbox_id in provider._local_teardown
        return True

    provider._backend.is_absent = MagicMock(side_effect=confirm_absence)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(type(provider), "_lark_integration_active", staticmethod(lambda *_args: False))
    monkeypatch.setattr(importlib.import_module(type(provider).__module__), "wait_for_sandbox_ready", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(importlib.import_module(type(provider).__module__), "wait_for_sandbox_ready_async", AsyncMock(return_value=True))

    if async_acquire:
        acquired = await provider.acquire_async("thread-failure-recovery", user_id="alice")
    else:
        acquired = provider.acquire("thread-failure-recovery", user_id="alice")

    assert acquired == info.sandbox_id
    assert provider._sandbox_infos[acquired] is fresh
    assert not provider._quarantine_store().contains(fresh)
    provider._backend.is_absent.assert_called_once_with(info.sandbox_id)


@pytest.mark.parametrize("blocked_by", ["existing-runtime", "probe-error", "peer"])
def test_quarantine_retirement_cannot_bypass_absence_or_ownership(failure_recovery_lifecycle, monkeypatch, blocked_by):
    provider, sandbox, shell, info = failure_recovery_lifecycle
    info.container_id = None
    shell.exec_command.side_effect = httpx.ReadTimeout("command response timed out")
    sandbox.execute_command("uncertain-command")
    provider.release(info.sandbox_id)
    provider._backend.create = MagicMock(side_effect=AssertionError("quarantine must be checked before creation"))
    provider._backend.is_absent = MagicMock(return_value=blocked_by == "peer")
    if blocked_by == "probe-error":
        provider._backend.is_absent.side_effect = RuntimeError("runtime unavailable")
    if blocked_by == "peer":
        monkeypatch.setattr(provider, "_claim_ownership", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(type(provider), "_lark_integration_active", staticmethod(lambda *_args: False))

    with pytest.raises(RuntimeError):
        provider._create_sandbox("thread-failure-recovery", info.sandbox_id, user_id="alice")

    provider._backend.create.assert_not_called()
    assert provider._quarantine_store().contains(info)
    assert info.sandbox_id not in provider._local_teardown
    if blocked_by == "peer":
        provider._backend.is_absent.assert_not_called()


def _prepare_quarantined_runtime_retry(lifecycle, monkeypatch, current):
    provider, sandbox, shell, old = lifecycle
    shell.exec_command.side_effect = httpx.ReadTimeout("uncertain command")
    sandbox.execute_command("uncertain-command")
    provider._backend.destroy.side_effect = RuntimeError("temporary stop failure")
    provider.release(old.sandbox_id)
    provider._backend.destroy.reset_mock()
    provider._backend.destroy.side_effect = None
    provider._backend.discover = MagicMock(return_value=None)
    provider._backend.inspect_runtime = MagicMock(return_value=current)
    provider._backend.create = MagicMock(return_value=current)
    provider._backend.is_absent = MagicMock(return_value=False)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(type(provider), "_lark_integration_active", staticmethod(lambda *_args: False))
    provider_mod = importlib.import_module(type(provider).__module__)
    monkeypatch.setattr(provider_mod, "wait_for_sandbox_ready", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(provider_mod, "wait_for_sandbox_ready_async", AsyncMock(return_value=True))
    return provider, old


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("initially_absent", [False, True], ids=["after-delete", "already-absent"])
@pytest.mark.parametrize("cleanup_failure", [False, True], ids=["complete", "cleanup-failed"])
async def test_absent_teardown_completion_precedes_quarantine_retirement_under_fences(failure_recovery_lifecycle, monkeypatch, async_acquire, initially_absent, cleanup_failure):
    old = failure_recovery_lifecycle[3]
    current = type(old)(old.sandbox_id, "", container_id=old.container_id)
    provider, old = _prepare_quarantined_runtime_retry(failure_recovery_lifecycle, monkeypatch, current)
    fresh = type(old)(old.sandbox_id, old.sandbox_url, container_id="new-generation")
    provider._backend.create.return_value = fresh
    provider._backend.is_absent.side_effect = [True] if initially_absent else [False, True]
    completed = []

    def complete_absent_teardown(sandbox_id):
        assert sandbox_id == old.sandbox_id
        assert provider._backend.is_absent.call_count == (1 if initially_absent else 2)
        lease = provider._ownership._leases[sandbox_id]
        assert lease.owner_id == provider._owner_id and lease.destroying is True
        assert sandbox_id in provider._local_teardown
        assert provider._quarantine_store().contains(old)
        provider._backend.create.assert_not_called()
        completed.append(sandbox_id)
        if cleanup_failure:
            raise RuntimeError("absent runtime cleanup incomplete")

    provider._backend.complete_absent_teardown.side_effect = complete_absent_teardown

    async def acquire():
        if async_acquire:
            return await provider.acquire_async("thread-failure-recovery", user_id="alice")
        return await asyncio.to_thread(provider.acquire, "thread-failure-recovery", user_id="alice")

    if cleanup_failure:
        with pytest.raises(RuntimeError, match="absent runtime cleanup incomplete"):
            await acquire()
        assert provider._quarantine_store().contains(old)
        provider._backend.create.assert_not_called()
    else:
        assert await acquire() == old.sandbox_id
        assert provider._sandbox_infos[old.sandbox_id] is fresh
        assert not provider._quarantine_store().contains(old)
    assert completed == [old.sandbox_id]
    provider._backend.complete_absent_teardown.assert_called_once_with(old.sandbox_id)
    assert old.sandbox_id not in provider._local_teardown


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("generation", ["container-generation-1", None], ids=["known-generation", "unknown-generation"])
async def test_quarantined_runtime_without_endpoint_is_deleted_before_replacement(failure_recovery_lifecycle, monkeypatch, async_acquire, generation):
    old = failure_recovery_lifecycle[3]
    current = type(old)(old.sandbox_id, "", container_id=generation)
    provider, old = _prepare_quarantined_runtime_retry(failure_recovery_lifecycle, monkeypatch, current)
    fresh = type(old)(old.sandbox_id, old.sandbox_url, container_id="new-generation")
    provider._backend.create.return_value = fresh
    operations = []

    def confirm_absence(sandbox_id):
        assert sandbox_id == old.sandbox_id
        assert provider._ownership.owner(sandbox_id) == provider._owner_id
        assert sandbox_id in provider._local_teardown
        operations.append("absence")
        return operations.count("absence") == 2

    def inspect_runtime(sandbox_id):
        assert provider._ownership.owner(sandbox_id) == provider._owner_id
        assert sandbox_id in provider._local_teardown
        operations.append("inspect")
        return current

    def destroy(info):
        assert info is current
        # Runtime inspection restores identity, not the original cleanup intent.
        # Force full replacement cleanup even after the deployment switches open.
        assert info.requires_replacement is True
        assert provider._ownership.owner(info.sandbox_id) == provider._owner_id
        assert info.sandbox_id in provider._local_teardown
        operations.append("destroy")

    provider._backend.is_absent.side_effect = confirm_absence
    provider._backend.inspect_runtime.side_effect = inspect_runtime
    provider._backend.destroy.side_effect = destroy

    if async_acquire:
        acquired = await provider.acquire_async("thread-failure-recovery", user_id="alice")
    else:
        acquired = await asyncio.to_thread(provider.acquire, "thread-failure-recovery", user_id="alice")

    assert acquired == old.sandbox_id
    assert operations == ["absence", "inspect", "destroy", "absence"]
    assert provider._sandbox_infos[acquired] is fresh
    assert not provider._quarantine_store().contains(old)


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_step", ["destroy", "absent-completion"])
async def test_cancelled_quarantine_retry_drains_cleanup_before_releasing_fences(failure_recovery_lifecycle, monkeypatch, blocked_step):
    old = failure_recovery_lifecycle[3]
    current = type(old)(old.sandbox_id, "", container_id=old.container_id)
    provider, old = _prepare_quarantined_runtime_retry(failure_recovery_lifecycle, monkeypatch, current)
    fresh = type(old)(old.sandbox_id, old.sandbox_url, container_id="new-generation")
    provider._backend.create.return_value = fresh
    cleanup_started = threading.Event()
    finish_cleanup = threading.Event()
    cleanup_finished = threading.Event()
    unlocked = threading.Event()
    provider._backend.is_absent.side_effect = [False, True]
    provider_mod = importlib.import_module(type(provider).__module__)
    original_unlock = provider_mod._unlock_file

    def wait_cleanup():
        lease = provider._ownership._leases[old.sandbox_id]
        assert lease.owner_id == provider._owner_id and lease.destroying is True
        assert old.sandbox_id in provider._local_teardown
        assert provider._quarantine_store().contains(old)
        cleanup_started.set()
        assert finish_cleanup.wait(5)
        cleanup_finished.set()

    def destroy(info):
        assert info is current
        assert info.requires_replacement is True
        if blocked_step == "destroy":
            wait_cleanup()

    def complete_absent_teardown(sandbox_id):
        assert sandbox_id == old.sandbox_id
        assert provider._backend.is_absent.call_count == 2
        if blocked_step == "absent-completion":
            wait_cleanup()

    def unlock(lock_file):
        assert cleanup_finished.is_set()
        assert not provider._quarantine_store().contains(old)
        original_unlock(lock_file)
        unlocked.set()

    provider._backend.destroy.side_effect = destroy
    provider._backend.complete_absent_teardown.side_effect = complete_absent_teardown
    monkeypatch.setattr(provider_mod, "_unlock_file", unlock)
    task = asyncio.create_task(provider.acquire_async("thread-failure-recovery", user_id="alice"))
    try:
        assert await asyncio.to_thread(cleanup_started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not unlocked.is_set()
        assert old.sandbox_id in provider._local_teardown
        assert provider._quarantine_store().contains(old)
        finish_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cleanup_finished.is_set() and unlocked.is_set()
        assert old.sandbox_id not in provider._local_teardown
        assert provider._sandbox_infos[old.sandbox_id] is fresh
    finally:
        finish_cleanup.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
async def test_old_quarantine_does_not_destroy_replacement_when_endpoint_is_missing(failure_recovery_lifecycle, monkeypatch, async_acquire):
    old = failure_recovery_lifecycle[3]
    replacement = type(old)(old.sandbox_id, old.sandbox_url, container_id="new-generation")
    provider, old = _prepare_quarantined_runtime_retry(failure_recovery_lifecycle, monkeypatch, replacement)

    if async_acquire:
        acquired = await provider.acquire_async("thread-failure-recovery", user_id="alice")
    else:
        acquired = await asyncio.to_thread(provider.acquire, "thread-failure-recovery", user_id="alice")

    assert acquired == old.sandbox_id
    provider._backend.destroy.assert_not_called()
    assert provider._sandbox_infos[acquired] is replacement
    # The live replacement proves the fenced old generation is absent, so its
    # stale record is pruned instead of stranding every future create on the
    # inspect-and-defer path. The replacement itself stays unfenced.
    assert not provider._quarantine_store().contains(old)
    assert not provider._quarantine_store().contains(replacement)
    provider._backend.complete_absent_teardown.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("final_probe", ["still-present", "unavailable"])
async def test_accepted_delete_keeps_quarantine_until_runtime_disappears(failure_recovery_lifecycle, monkeypatch, async_acquire, final_probe):
    from deerflow.community.aio_sandbox.aio_sandbox_provider import SandboxPolicyReplacementDeferredError

    old = failure_recovery_lifecycle[3]
    current = type(old)(old.sandbox_id, "", container_id=old.container_id)
    provider, old = _prepare_quarantined_runtime_retry(failure_recovery_lifecycle, monkeypatch, current)
    provider._backend.is_absent.return_value = False
    expected_error = SandboxPolicyReplacementDeferredError
    if final_probe == "unavailable":
        expected_error = RuntimeError
        provider._backend.is_absent.side_effect = [False, RuntimeError("final presence probe unavailable")]

    with pytest.raises(expected_error):
        if async_acquire:
            await provider.acquire_async("thread-failure-recovery", user_id="alice")
        else:
            await asyncio.to_thread(provider.acquire, "thread-failure-recovery", user_id="alice")

    provider._backend.destroy.assert_called_once_with(current)
    provider._backend.create.assert_not_called()
    assert provider._quarantine_store().contains(old)
    assert old.sandbox_id not in provider._local_teardown

    fresh = type(old)(old.sandbox_id, old.sandbox_url, container_id="new-generation")
    provider._backend.is_absent.side_effect = None
    provider._backend.is_absent.return_value = True
    provider._backend.create.return_value = fresh
    if async_acquire:
        acquired = await provider.acquire_async("thread-failure-recovery", user_id="alice")
    else:
        acquired = await asyncio.to_thread(provider.acquire, "thread-failure-recovery", user_id="alice")

    assert provider._sandbox_infos[acquired] is fresh
    assert not provider._quarantine_store().contains(old)


@pytest.mark.parametrize("blocked_by", ["presence", "inspection", "storage", "peer", "local-reservation", "mismatched-identity"])
def test_quarantined_runtime_retry_fails_closed_before_destroy(failure_recovery_lifecycle, monkeypatch, blocked_by):
    old = failure_recovery_lifecycle[3]
    current = type(old)(old.sandbox_id, "", container_id=old.container_id)
    provider, old = _prepare_quarantined_runtime_retry(failure_recovery_lifecycle, monkeypatch, current)
    expected_error = RuntimeError
    if blocked_by == "presence":
        provider._backend.is_absent.side_effect = RuntimeError("presence unavailable")
    elif blocked_by == "inspection":
        provider._backend.inspect_runtime.side_effect = RuntimeError("runtime inspection unavailable")
    elif blocked_by == "storage":
        expected_error = PermissionError
        store = provider._quarantine_store()
        original_contains = store.contains

        def contains(info):
            if info is current:
                raise PermissionError("quarantine unavailable")
            return original_contains(info)

        monkeypatch.setattr(store, "contains", contains)
    elif blocked_by == "peer":
        monkeypatch.setattr(provider, "_claim_ownership", lambda *_args, **_kwargs: False)
    elif blocked_by == "local-reservation":
        provider._local_teardown.add(old.sandbox_id)
    elif blocked_by == "mismatched-identity":
        provider._backend.inspect_runtime.return_value = type(old)("another-sandbox", "", container_id=old.container_id)

    with pytest.raises(expected_error):
        provider.acquire("thread-failure-recovery", user_id="alice")

    provider._backend.destroy.assert_not_called()
    provider._backend.create.assert_not_called()
    assert provider._quarantine_store().contains(old)
    provider._backend.complete_absent_teardown.assert_not_called()
    if blocked_by in {"peer", "local-reservation"}:
        provider._backend.is_absent.assert_not_called()
        provider._backend.inspect_runtime.assert_not_called()
    if blocked_by == "local-reservation":
        provider._local_teardown.discard(old.sandbox_id)
    else:
        assert old.sandbox_id not in provider._local_teardown


def _absent_remote_sandbox(url, **kwargs):
    import requests

    response = requests.Response()
    if url.endswith("/presence"):
        response.status_code = 200
        response._content = json.dumps({"sandbox_id": url.split("/")[-2], "exists": False}).encode()
    else:
        response.status_code = 404
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("blocked_by", ["unowned", "peer-owned", "local-reservation"])
@pytest.mark.parametrize("rejection", ["broker-mode", "missing-capacity", "insufficient-capacity", "malformed-body", "invalid-url", "invalid-host", "invalid-idna", "invalid-label"])
async def test_remote_creation_metadata_rejection_uses_fenced_cleanup(failure_recovery_lifecycle, monkeypatch, async_acquire, blocked_by, rejection):
    import json

    import requests

    from deerflow.community.aio_sandbox import aio_sandbox_provider as provider_mod
    from deerflow.community.aio_sandbox import remote_backend as remote_mod

    provider, _, _, old = failure_recovery_lifecycle
    sid = "new-sandbox"
    provider._backend = remote_mod.RemoteSandboxBackend("http://provisioner:8002", max_shell_sessions=None if rejection == "broker-mode" else 13)
    monkeypatch.setattr(provider_mod, "SANDBOX_LOCAL_PROVIDER_READY_TIMEOUT", 1)
    monkeypatch.setattr(provider, "_sandbox_id_for_thread", lambda *_args: sid)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(provider, "_lark_integration_active", lambda *_args: rejection == "broker-mode")
    monkeypatch.setattr(provider, "_lark_broker_active", lambda *_args: rejection == "broker-mode")
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda _uid: False)
    if blocked_by == "peer-owned":
        monkeypatch.setattr(provider, "_claim_ownership", lambda *_args, **_kwargs: False)

    def response(status, payload):
        result = requests.Response()
        result.status_code = status
        result._content = json.dumps(payload).encode()
        return result

    monkeypatch.setattr(requests, "get", _absent_remote_sandbox)
    payload = {"sandbox_url": "http://sandbox", "container_id": "created-pod", "lark_cli_broker": False}
    if rejection == "insufficient-capacity":
        payload["max_shell_sessions"] = 10
    elif rejection == "invalid-url":
        payload["sandbox_url"] = "http://sandbox:99999"
    elif rejection == "invalid-host":
        payload["sandbox_url"] = "http://999.1.1.1:31001"
    elif rejection == "invalid-idna":
        payload["sandbox_url"] = "http://xn--a:31001"
    elif rejection == "invalid-label":
        payload["sandbox_url"] = "http://a..b:31001"

    def post(*_args, **_kwargs):
        if blocked_by == "local-reservation":
            provider._local_teardown.add(sid)
        if rejection == "malformed-body":
            malformed = requests.Response()
            malformed.status_code = 200
            malformed._content = b"<html>gateway error</html>"
            return malformed
        return response(200, payload)

    monkeypatch.setattr(requests, "post", post)
    deleted_under_fence = []

    def delete(*_args, **_kwargs):
        deleted_under_fence.append((provider._ownership.owner(sid), sid in provider._local_teardown))
        return response(200, {})

    monkeypatch.setattr(requests, "delete", delete)

    message = {
        "broker-mode": "broker mode",
        "missing-capacity": "version skew",
        "insufficient-capacity": "insufficient shell-session capacity",
        "malformed-body": "invalid JSON",
        "invalid-url": "invalid sandbox_url",
        "invalid-host": "invalid sandbox_url",
        "invalid-idna": "invalid sandbox_url",
        "invalid-label": "invalid sandbox_url",
    }[rejection]
    with pytest.raises(RuntimeError, match=message):
        if async_acquire:
            await provider.acquire_async("new-thread", user_id="alice")
        else:
            await asyncio.to_thread(provider.acquire, "new-thread", user_id="alice")

    assert deleted_under_fence == ([(provider._owner_id, True)] if blocked_by == "unowned" else [])
    assert sid not in provider._sandboxes
    assert old.sandbox_id in provider._sandboxes
    provider._local_teardown.discard(sid)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
async def test_remote_creation_unconfirmed_status_skips_fenced_cleanup(failure_recovery_lifecycle, monkeypatch, async_acquire):
    import json

    import requests

    from deerflow.community.aio_sandbox import remote_backend as remote_mod

    provider = failure_recovery_lifecycle[0]
    sid = "new-sandbox"
    provider._backend = remote_mod.RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(provider, "_sandbox_id_for_thread", lambda *_args: sid)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(provider, "_lark_integration_active", lambda *_args: False)
    monkeypatch.setattr(provider, "_lark_broker_active", lambda *_args: False)
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda _uid: False)

    def response(status, payload):
        result = requests.Response()
        result.status_code = status
        result._content = json.dumps(payload).encode()
        return result

    monkeypatch.setattr(requests, "get", _absent_remote_sandbox)
    unconfirmed = requests.Response()
    unconfirmed.status_code = 302
    unconfirmed._content = b""
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: unconfirmed)
    monkeypatch.setattr(requests, "delete", lambda *_args, **_kwargs: pytest.fail("an unconfirmed create must not reach fenced cleanup"))

    with pytest.raises(RuntimeError, match="HTTP 302"):
        if async_acquire:
            await provider.acquire_async("new-thread", user_id="alice")
        else:
            await asyncio.to_thread(provider.acquire, "new-thread", user_id="alice")

    assert sid not in provider._sandboxes
    assert sid not in provider._local_teardown


@pytest.mark.asyncio
async def test_cancelled_remote_creation_drains_metadata_rejection_cleanup(failure_recovery_lifecycle, monkeypatch):
    import json

    import requests

    from deerflow.community.aio_sandbox import remote_backend as remote_mod

    provider = failure_recovery_lifecycle[0]
    sid = "new-sandbox"
    provider._backend = remote_mod.RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(provider, "_sandbox_id_for_thread", lambda *_args: sid)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(provider, "_lark_integration_active", lambda *_args: True)
    monkeypatch.setattr(provider, "_lark_broker_active", lambda *_args: True)
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda _uid: False)
    post_started = threading.Event()
    finish_post = threading.Event()
    cleanup_started = threading.Event()
    finish_cleanup = threading.Event()
    cleanup_finished = threading.Event()

    def response(status, payload):
        result = requests.Response()
        result.status_code = status
        result._content = json.dumps(payload).encode()
        return result

    def post(*_args, **_kwargs):
        post_started.set()
        assert finish_post.wait(5)
        return response(200, {"sandbox_url": "http://sandbox", "container_id": "created-pod", "lark_cli_broker": False})

    def delete(*_args, **_kwargs):
        assert provider._ownership.owner(sid) == provider._owner_id
        assert sid in provider._local_teardown
        cleanup_started.set()
        assert finish_cleanup.wait(5)
        cleanup_finished.set()
        return response(200, {})

    monkeypatch.setattr(requests, "get", _absent_remote_sandbox)
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "delete", delete)
    task = asyncio.create_task(provider.acquire_async("new-thread", user_id="alice"))
    try:
        assert await asyncio.to_thread(post_started.wait, 5)
        task.cancel()
        finish_post.set()
        assert await asyncio.to_thread(cleanup_started.wait, 5)
        assert not task.done()
        finish_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cleanup_finished.is_set()
        assert sid not in provider._local_teardown
        assert sid not in provider._sandboxes
    finally:
        finish_post.set()
        finish_cleanup.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, RuntimeError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("error_type", [PermissionError, RuntimeError], ids=["storage-error", "policy-error"])
async def test_discovery_policy_failure_after_publish_closes_client_without_destroy(failure_recovery_lifecycle, monkeypatch, async_acquire, error_type):
    provider, _, _, old = failure_recovery_lifecycle
    discovered = type(old)("discovered-sandbox", "http://sandbox", container_id="discovered-generation")
    provider._backend.discover = MagicMock(return_value=discovered)
    provider._backend.create = MagicMock(side_effect=AssertionError("discovered Pod must not be recreated"))
    monkeypatch.setattr(provider, "_sandbox_id_for_thread", lambda *_args: discovered.sandbox_id)
    monkeypatch.setattr(provider, "_lark_integration_active", lambda *_args: False)
    provider_mod = importlib.import_module(type(provider).__module__)
    client = MagicMock()
    monkeypatch.setattr(provider_mod, "AioSandbox", MagicMock(return_value=client))
    published = False
    original_publish = provider._publish_ownership

    def publish(sandbox_id):
        nonlocal published
        original_publish(sandbox_id)
        published = True

    store = provider._quarantine_store()
    original_contains = store.contains

    def contains(info):
        if published:
            raise error_type("policy check failed after ownership publish")
        return original_contains(info)

    monkeypatch.setattr(provider, "_publish_ownership", publish)
    monkeypatch.setattr(store, "contains", contains)

    with pytest.raises(error_type, match="policy check failed after ownership publish"):
        if async_acquire:
            await provider.acquire_async("new-thread", user_id="alice")
        else:
            await asyncio.to_thread(provider.acquire, "new-thread", user_id="alice")

    client.close.assert_called_once_with()
    provider._backend.destroy.assert_not_called()
    assert discovered.sandbox_id not in provider._sandboxes
    assert old.sandbox_id in provider._sandboxes


@pytest.mark.asyncio
@pytest.mark.parametrize("async_create", [False, True])
@pytest.mark.parametrize("failure", ["probe", "storage", "policy"])
@pytest.mark.parametrize("peer_owned", [False, True])
async def test_post_creation_policy_failure_uses_fenced_rollback(failure_recovery_lifecycle, monkeypatch, async_create, failure, peer_owned):
    provider, _, _, old = failure_recovery_lifecycle
    fresh = type(old)("new-sandbox", "http://fresh", container_id="fresh-generation")
    provider._backend.create = MagicMock(return_value=fresh)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(type(provider), "_lark_integration_active", staticmethod(lambda *_args: False))
    monkeypatch.setattr(importlib.import_module(type(provider).__module__), "wait_for_sandbox_ready", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(importlib.import_module(type(provider).__module__), "wait_for_sandbox_ready_async", AsyncMock(return_value=True))

    def check_policy(info, _user):
        if failure == "policy":
            info.requires_replacement = True
        elif failure == "storage":
            raise PermissionError("quarantine unavailable")
        else:
            raise RuntimeError("capability unknown")

    monkeypatch.setattr(provider, "_check_sandbox_reuse_policy", check_policy)
    if peer_owned:
        monkeypatch.setattr(provider, "_claim_ownership", lambda *_args, **_kwargs: False)

    with pytest.raises((RuntimeError, PermissionError)):
        if async_create:
            await provider._create_sandbox_async("new-thread", fresh.sandbox_id, user_id="alice")
        else:
            provider._create_sandbox("new-thread", fresh.sandbox_id, user_id="alice")

    assert fresh.sandbox_id not in provider._sandbox_infos
    assert fresh.sandbox_id not in provider._local_teardown
    if peer_owned:
        provider._backend.destroy.assert_not_called()
    else:
        provider._backend.destroy.assert_called_once_with(fresh)


@pytest.mark.parametrize("source", ["active", "warm", "discovered"])
@pytest.mark.parametrize("actual_broker", [False, True])
def test_mode_mismatch_refreshes_capabilities_before_replacing_pod(failure_recovery_lifecycle, monkeypatch, source, actual_broker):
    from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend
    from deerflow.config import app_config
    from deerflow.integrations import lark_cli

    provider, sandbox, _, info = failure_recovery_lifecycle
    info.lark_cli_broker = sandbox.lark_cli_broker = actual_broker
    provider._backend = RemoteSandboxBackend("http://provisioner:8002")
    provider._backend.destroy = MagicMock()
    provider._backend.create = MagicMock()
    provider._backend.discover = MagicMock(return_value=info)
    monkeypatch.setattr("requests.Session.get", lambda *a, **kw: SimpleNamespace(status_code=200))
    monkeypatch.setattr(type(provider), "_lark_integration_active", staticmethod(lambda *_args: True))
    monkeypatch.setattr(provider, "_check_tracked_sandbox_alive", lambda *_args: True)
    config = SimpleNamespace(sandbox=SimpleNamespace(use="deerflow.community.aio_sandbox:AioSandboxProvider", provisioner_url="http://provisioner:8002"))
    monkeypatch.setattr(app_config, "get_app_config", lambda: config)
    monkeypatch.setattr(lark_cli.sandbox_lark_broker_active, "_cache", {}, raising=False)
    probe = MagicMock(side_effect=[{"lark_cli_broker_image": not actual_broker}, {"lark_cli_broker_image": actual_broker}])
    monkeypatch.setattr(lark_cli, "_probe_provisioner_capabilities", probe)
    assert lark_cli.sandbox_lark_broker_active(config) is not actual_broker
    if source != "active":
        provider.release(info.sandbox_id)
        if source == "discovered":
            provider._warm_pool.clear()

    assert provider.acquire("thread-failure-recovery", user_id="alice") == info.sandbox_id

    assert provider.get(info.sandbox_id).lark_cli_broker is actual_broker
    assert info.requires_replacement is False
    assert probe.call_count == 2
    provider._backend.destroy.assert_not_called()
    provider._backend.create.assert_not_called()


@pytest.mark.parametrize("source", ["active", "warm", "discovered"])
def test_probe_recovery_cannot_readmit_non_broker_generation(failure_recovery_lifecycle, monkeypatch, source):
    """Capability recovery must validate every reuse path before executing."""
    import json

    from deerflow.community.aio_sandbox import aio_sandbox_provider as provider_mod
    from deerflow.community.aio_sandbox import remote_backend as remote_mod
    from deerflow.config import app_config
    from deerflow.integrations import lark_cli

    provider, _, shell, info = failure_recovery_lifecycle
    provider._backend = remote_mod.RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(provider_mod.AioSandboxProvider, "_lark_integration_active", staticmethod(lambda *_args: True))
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(provider_mod, "wait_for_sandbox_ready", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda *_args: False)
    config = SimpleNamespace(sandbox=SimpleNamespace(use="deerflow.community.aio_sandbox:AioSandboxProvider", provisioner_url="http://provisioner:8002"))
    monkeypatch.setattr(app_config, "get_app_config", lambda: config)
    capability = MagicMock()
    capability.__enter__.return_value = capability
    capability.read.return_value = json.dumps({"lark_cli_init_image": True, "lark_cli_broker_image": True}).encode()
    probe = MagicMock(side_effect=[TimeoutError("capability timeout"), capability])
    monkeypatch.setattr(lark_cli.urllib.request, "urlopen", probe)
    monkeypatch.setattr(lark_cli.sandbox_lark_broker_active, "_cache", {}, raising=False)
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(lark_cli, "time", SimpleNamespace(monotonic=lambda: clock.now))
    old_exists = [True]

    def response(payload, status=200):
        return SimpleNamespace(status_code=status, ok=status == 200, json=lambda: payload, raise_for_status=lambda: None)

    def get(url, **_kwargs):
        if url.endswith("/presence"):
            return response({"sandbox_id": info.sandbox_id, "exists": old_exists[0], "container_id": info.generation if old_exists[0] else None})
        return response({**info.to_dict(), "status": "Running", "pod_ready": True, "service_pod_uid": info.generation, "sandbox_crash_looping": False}, 200 if old_exists[0] else 404)

    monkeypatch.setattr(remote_mod.requests.Session, "get", lambda *a, **kw: response({}))

    def delete(*_args, **_kwargs):
        assert provider._ownership.owner(info.sandbox_id) == provider._owner_id
        old_exists[0] = False
        return response({})

    def post(*_args, **kwargs):
        assert kwargs["json"]["provision_lark_cli_broker"] is True
        return response({"sandbox_url": info.sandbox_url, "lark_cli_broker": True, "container_id": "broker-generation"})

    monkeypatch.setattr(remote_mod.requests, "get", get)
    monkeypatch.setattr(remote_mod.requests, "delete", delete)
    monkeypatch.setattr(remote_mod.requests, "post", post)
    if source != "active":
        provider.release(info.sandbox_id)
        if source == "discovered":
            provider._warm_pool.clear()
    # Probe outage: the attested non-broker generation keeps serving. Its own
    # attestation outranks the unreachable deployment-level probe; execution
    # never ran, so nothing here weakens the credential-placement guarantee.
    assert provider.acquire("thread-failure-recovery", user_id="alice") == info.sandbox_id
    assert provider.get(info.sandbox_id).lark_cli_broker is False
    shell.exec_command.assert_not_called()
    clock.now += lark_cli.LARK_BROKER_MODE_PROBE_RETRY_SECONDS + 1
    # Probe recovered and now requires broker: every reuse path must replace the
    # stale generation instead of readmitting it.
    assert provider.acquire("thread-failure-recovery", user_id="alice") == info.sandbox_id
    assert provider.get(info.sandbox_id).lark_cli_broker is True
    assert provider._sandbox_infos[info.sandbox_id].container_id == "broker-generation"
    shell.exec_command.assert_not_called()
    assert probe.call_count == 2


def test_acquire_recycles_quarantined_cached_sandbox_inline(tmp_path, monkeypatch):
    """A failed release recycle must not wedge the thread: the next acquire destroys the fenced residue."""
    provider, sandbox, aio_mod = _make_provider_with_active_sandbox(tmp_path, "sandbox-q-residue")
    info = provider._sandbox_infos["sandbox-q-residue"]
    info.container_id = "generation-dirty"
    sandbox.requires_container_recycle = True
    provider._thread_sandboxes[("alice", "thread-q")] = "sandbox-q-residue"
    provider._quarantine_store().mark(info)
    provider._backend.discover = MagicMock(return_value=None)
    monkeypatch.setattr(provider, "_sandbox_id_for_thread", lambda *_args: "sandbox-q-residue")
    monkeypatch.setattr(provider, "_ensure_skills_projection", lambda *_args: None)
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path / "state"))
    monkeypatch.setattr(provider, "_create_sandbox", lambda *_args, **_kwargs: "sandbox-q-residue")

    assert provider.acquire("thread-q", user_id="alice") == "sandbox-q-residue"

    provider._backend.destroy.assert_called_once_with(info)
    assert "sandbox-q-residue" not in provider._sandboxes


def test_pending_create_allows_upload_acquire_without_recycling_live_run(failure_recovery_lifecycle, monkeypatch):
    from deerflow.sandbox.lease import discard_sandbox_lease_manager, get_sandbox_lease_manager

    provider, sandbox, shell, info = failure_recovery_lifecycle
    manager = get_sandbox_lease_manager(provider)
    manager.retain("running-agent", info.sandbox_id, thread_id="thread-failure-recovery", user_id="alice")
    entered, complete = threading.Event(), threading.Event()
    results: list[str] = []

    def create_session(id, **_kwargs):
        entered.set()
        assert complete.wait(timeout=5)
        return SimpleNamespace(data=SimpleNamespace(session_id=id))

    shell.create_session.side_effect = create_session
    runner = threading.Thread(target=lambda: results.append(sandbox.execute_command_in_scope("first", scope_id="running-agent")))
    try:
        runner.start()
        assert entered.wait(timeout=5)
        assert manager.acquire("upload", "thread-failure-recovery", user_id="alice") == info.sandbox_id
        assert provider.get(info.sandbox_id) is sandbox
        provider._backend.destroy.assert_not_called()
        assert not provider._quarantine_store().contains(info)
        complete.set()
        runner.join(timeout=5)
        assert not runner.is_alive()
        assert results == ["next-turn"]
        assert sandbox.execute_command_in_scope("second", scope_id="running-agent") == "next-turn"
        manager.release("upload")
        assert provider.get(info.sandbox_id) is sandbox
        manager.release("running-agent")
        provider._backend.destroy.assert_not_called()
    finally:
        complete.set()
        if runner.ident is not None:
            runner.join(timeout=5)
        discard_sandbox_lease_manager(provider)


def test_uncertain_runtime_preserves_live_holders_until_final_release(failure_recovery_lifecycle):
    from deerflow.sandbox.lease import discard_sandbox_lease_manager, get_sandbox_lease_manager

    provider, sandbox, _, info = failure_recovery_lifecycle
    manager = get_sandbox_lease_manager(provider)
    manager.retain("parent", info.sandbox_id, thread_id="thread-failure-recovery", user_id="alice")
    manager.reuse_or_acquire("fork", info.sandbox_id, thread_id="fork-thread", user_id="alice", release_on_last=False, allow_unscoped_borrow=True)
    sandbox._default_shell_corrupted = True
    try:
        provider.release(info.sandbox_id)
        provider.destroy(info.sandbox_id)
        assert provider.get(info.sandbox_id) is sandbox
        provider._backend.destroy.assert_not_called()
        with pytest.raises(RuntimeError, match="deferred|recycle did not complete"):
            manager.acquire("upload", "thread-failure-recovery", user_id="alice")
        assert manager.binding_for("upload") is None
        provider._backend.destroy.assert_not_called()
        manager.release("parent")
        assert provider.get(info.sandbox_id) is sandbox
        provider._backend.destroy.assert_not_called()
        manager.release("fork")
        provider._backend.destroy.assert_called_once_with(info)
        assert provider.get(info.sandbox_id) is None
        assert provider._quarantine_store().contains(info)
    finally:
        discard_sandbox_lease_manager(provider)


@pytest.mark.parametrize("plane", ["shell", "bash"])
def test_idle_release_quarantines_abandoned_pending_create(failure_recovery_lifecycle, plane):
    provider, sandbox, _, info = failure_recovery_lifecycle
    sandbox._begin_session_creation(plane, "abandoned-session")
    assert sandbox.has_pending_session_creates is True
    assert sandbox.requires_container_recycle is False

    provider.release(info.sandbox_id)

    provider._backend.destroy.assert_called_once_with(info)
    assert provider.get(info.sandbox_id) is None
    assert info.sandbox_id not in provider._warm_pool
    assert provider._quarantine_store().contains(info)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
async def test_lease_acquire_can_replace_its_own_fenced_generation(failure_recovery_lifecycle, async_acquire):
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider, sandbox, _, info = failure_recovery_lifecycle
    sandbox._default_shell_corrupted = True
    fresh = type(info)(info.sandbox_id, info.sandbox_url, container_id="container-generation-2", lark_cli_broker=False)
    provider._backend.discover = MagicMock(return_value=fresh)
    manager = get_sandbox_lease_manager(provider)

    if async_acquire:
        acquired = await manager.acquire_async("next-run", "thread-failure-recovery", user_id="alice")
    else:
        acquired = await asyncio.to_thread(manager.acquire, "next-run", "thread-failure-recovery", user_id="alice")

    assert acquired == info.sandbox_id
    assert manager.binding_for("next-run") == info.sandbox_id
    assert provider.get(acquired) is not sandbox
    assert provider._sandbox_infos[acquired].container_id == fresh.container_id
    provider._backend.destroy.assert_called_once_with(info)
    await manager.release_async("next-run")


@pytest.mark.parametrize("blocked_by", ["local", "ownership"])
def test_inline_recycle_reports_a_refused_teardown_as_deferred(failure_recovery_lifecycle, blocked_by, monkeypatch):
    provider, sandbox, _, info = failure_recovery_lifecycle
    sandbox._default_shell_corrupted = True
    if blocked_by == "local":
        provider._local_teardown.add(info.sandbox_id)
    else:
        monkeypatch.setattr(provider, "_claim_ownership", lambda *_args, **_kwargs: False)
    assert provider._recycle_fenced_tracked_sandbox(info.sandbox_id) is False
    assert provider.get(info.sandbox_id) is sandbox
    provider._backend.destroy.assert_not_called()


def test_acquire_recycle_failure_defers_with_quarantine_reason(tmp_path, monkeypatch):
    """When the inline recycle cannot destroy the residue, acquire defers with an accurate reason."""
    provider, sandbox, aio_mod = _make_provider_with_active_sandbox(tmp_path, "sandbox-q-stuck")
    info = provider._sandbox_infos["sandbox-q-stuck"]
    info.container_id = "generation-stuck"
    sandbox.requires_container_recycle = True
    provider._thread_sandboxes[("alice", "thread-stuck")] = "sandbox-q-stuck"
    provider._quarantine_store().mark(info)
    provider._backend.destroy = MagicMock(side_effect=RuntimeError("docker daemon down"))
    monkeypatch.setattr(provider, "_sandbox_id_for_thread", lambda *_args: "sandbox-q-stuck")
    monkeypatch.setattr(provider, "_ensure_skills_projection", lambda *_args: None)

    with pytest.raises(aio_mod.SandboxPolicyReplacementDeferredError, match="quarantined"):
        provider.acquire("thread-stuck", user_id="alice")

    provider._backend.destroy.assert_called_once_with(info)
    assert provider._quarantine_store().contains(info)


@pytest.mark.parametrize("attested", [False, True])
def test_reuse_policy_defers_to_attested_mode_when_probe_unavailable(tmp_path, monkeypatch, attested):
    """A Pod-attested mode outranks an unavailable deployment-level capabilities probe."""
    from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend
    from deerflow.integrations import lark_cli

    provider, _, aio_mod = _make_provider_with_active_sandbox(tmp_path, "sandbox-attested")
    provider._backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_integration_active", staticmethod(lambda *_args: True))

    def _probe_unknown(*_args, **_kwargs):
        raise lark_cli.LarkBrokerCapabilityUnknownError("capability is unknown")

    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_broker_active", staticmethod(_probe_unknown))
    info = provider._sandbox_infos["sandbox-attested"]
    info.lark_cli_broker = attested

    provider._check_sandbox_reuse_policy(info, "alice")

    assert info.requires_replacement is False


@pytest.mark.parametrize("source", ["active", "warm", "discovered"])
@pytest.mark.parametrize("required_broker", [False, True])
def test_unattested_broker_mode_refuses_acquire_without_deleting_pod(failure_recovery_lifecycle, monkeypatch, source, required_broker):
    """Version skew must refuse admission while preserving the existing Pod."""
    from deerflow.community.aio_sandbox import remote_backend as remote_mod

    provider, sandbox, _, info = failure_recovery_lifecycle
    info.lark_cli_broker = sandbox.lark_cli_broker = None
    if source != "active":
        provider.release(info.sandbox_id)
        if source == "discovered":
            provider._warm_pool.clear()
            provider._warm_pool_identity.clear()
    backend = remote_mod.RemoteSandboxBackend("http://provisioner:8002")
    backend.discover = MagicMock(return_value=info)
    backend.destroy = MagicMock()
    backend.create = MagicMock(side_effect=AssertionError("must preserve the existing Pod"))
    provider._backend = backend
    monkeypatch.setattr(provider, "_lark_integration_active", lambda *_args: True)
    probe = MagicMock(return_value=required_broker)
    monkeypatch.setattr(provider, "_lark_broker_active", probe)

    with pytest.raises(RuntimeError, match="broker mode is unverified"):
        provider.acquire("thread-failure-recovery", user_id="alice")

    assert info.requires_replacement is False
    backend.destroy.assert_not_called()
    backend.create.assert_not_called()
    probe.assert_not_called()


def test_reuse_policy_stays_fail_closed_for_unattested_mode_when_probe_unavailable(tmp_path, monkeypatch):
    """Without a Pod attestation there is no stronger evidence: probe failure keeps refusing reuse."""
    from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend
    from deerflow.integrations import lark_cli

    provider, _, aio_mod = _make_provider_with_active_sandbox(tmp_path, "sandbox-unattested")
    provider._backend = RemoteSandboxBackend("http://provisioner:8002")
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_integration_active", staticmethod(lambda *_args: True))

    def _probe_unknown(*_args, **_kwargs):
        raise lark_cli.LarkBrokerCapabilityUnknownError("capability is unknown")

    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_lark_broker_active", staticmethod(_probe_unknown))
    info = provider._sandbox_infos["sandbox-unattested"]
    info.lark_cli_broker = None

    with pytest.raises(aio_mod.SandboxBrokerModeUnverifiedError, match="broker mode is unverified"):
        provider._check_sandbox_reuse_policy(info, "alice")


def test_reused_active_sandbox_requires_matching_releases(tmp_path):
    """The execution lease manager keeps AIO clients active until the final holder exits."""
    from deerflow.sandbox.lease import SandboxLeaseManager

    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-lease")
    provider._active_sandbox_identity["sandbox-lease"] = ("owner-upload", "thread-lease")
    provider._thread_sandboxes[("owner-upload", "thread-lease")] = "sandbox-lease"
    manager = SandboxLeaseManager(provider)
    try:
        for owner in ("active-run", "temporary-upload"):
            manager.retain(owner, "sandbox-lease", thread_id="thread-lease", user_id="owner-upload")

        manager.release("temporary-upload")
        assert "sandbox-lease" in provider._sandboxes
        assert "sandbox-lease" not in provider._warm_pool
        sandbox.close.assert_not_called()

        manager.release("active-run")
        assert "sandbox-lease" not in provider._sandboxes
        assert "sandbox-lease" in provider._warm_pool
        sandbox.close.assert_called_once_with()
    finally:
        manager.close()


def test_release_closes_cached_sandbox_client(tmp_path):
    """release() must close the host-side client owned by the cached AioSandbox (#2872)."""
    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-rel")

    provider.release("sandbox-rel")

    sandbox.close.assert_called_once_with()
    # And the sandbox is parked in the warm pool (container still running).
    assert "sandbox-rel" in provider._warm_pool
    assert "sandbox-rel" not in provider._sandboxes


def test_destroy_closes_cached_sandbox_client(tmp_path):
    """destroy() must close the host-side client before backend container teardown (#2872)."""
    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-destroy")
    backend_destroy = provider._backend.destroy

    provider.destroy("sandbox-destroy")

    sandbox.close.assert_called_once_with()
    backend_destroy.assert_called_once()
    assert "sandbox-destroy" not in provider._sandboxes
    assert "sandbox-destroy" not in provider._sandbox_infos


def test_destroy_reports_false_when_teardown_is_deferred(tmp_path):
    """An explicit destroy under an active execution lease must surface the
    deferral instead of letting the caller assume the container is gone."""
    import threading

    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-destroy-defer")
    manager = get_sandbox_lease_manager(provider)
    # reserve_idle_teardown is re-entrant per worker, so the competing
    # reservation must come from another thread to force the deferral.
    hold = threading.Event()
    release = threading.Event()

    def hold_teardown():
        with manager.reserve_idle_teardown("sandbox-destroy-defer") as reserved:
            assert reserved
            hold.set()
            release.wait(5)

    worker = threading.Thread(target=hold_teardown, daemon=True)
    worker.start()
    assert hold.wait(5)
    try:
        assert provider.destroy("sandbox-destroy-defer") is False
    finally:
        release.set()
        worker.join(5)

    provider._backend.destroy.assert_not_called()
    sandbox.close.assert_not_called()
    assert "sandbox-destroy-defer" in provider._sandboxes
    assert provider.destroy("sandbox-destroy-defer") is True
    provider._backend.destroy.assert_called_once()


def test_shutdown_closes_all_active_sandbox_clients(tmp_path):
    """shutdown() must close every cached AioSandbox client during teardown (#2872)."""
    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-shut")

    provider.shutdown()

    sandbox.close.assert_called_once_with()
    provider._backend.destroy.assert_called_once()
    assert provider._sandboxes == {}


@pytest.mark.asyncio
async def test_reset_closes_acquire_serializer_executor(tmp_path):
    provider = _make_provider(tmp_path)
    async with provider._acquire_serializer.hold_async(("alice", "thread-reset")):
        pass
    worker_threads = tuple(provider._acquire_serializer.executor._threads)
    assert worker_threads

    provider.reset()

    for thread in worker_threads:
        thread.join(timeout=2)
    assert all(not thread.is_alive() for thread in worker_threads)
    with pytest.raises(RuntimeError, match="closed"):
        async with provider._acquire_serializer.hold_async(("alice", "thread-after-reset")):
            pass


def test_release_dirty_sandbox_branches_before_warm_pool(
    tmp_path,
):
    provider, sandbox, _ = _make_provider_with_active_sandbox(
        tmp_path,
        "sandbox-dirty",
    )
    sandbox.requires_container_recycle = True

    observed: dict[str, bool] = {}

    def destroy_tracked(
        sandbox_id,
        *,
        still_reapable,
        ref=None,
    ):
        observed["active_before_destroy"] = provider._sandboxes.get(sandbox_id) is sandbox
        observed["warm_before_destroy"] = sandbox_id in provider._warm_pool
        observed["still_reapable"] = still_reapable()

    provider._destroy_tracked = MagicMock(side_effect=destroy_tracked)

    provider.release("sandbox-dirty")

    assert observed == {
        "active_before_destroy": True,
        "warm_before_destroy": False,
        "still_reapable": True,
    }


def test_release_dirty_sandbox_destroys_container_instead_of_warming(
    tmp_path,
):
    provider, sandbox, _ = _make_provider_with_active_sandbox(
        tmp_path,
        "sandbox-dirty-destroy",
    )
    sandbox.requires_container_recycle = True
    info = provider._sandbox_infos["sandbox-dirty-destroy"]

    provider.release("sandbox-dirty-destroy")

    assert "sandbox-dirty-destroy" not in provider._warm_pool
    assert "sandbox-dirty-destroy" not in provider._sandboxes
    assert "sandbox-dirty-destroy" not in provider._sandbox_infos

    sandbox.close.assert_called_once_with()
    provider._backend.destroy.assert_called_once_with(info)


def test_release_dirty_sandbox_destroy_failure_is_logged_without_warming(
    tmp_path,
    caplog,
):
    provider, sandbox, _ = _make_provider_with_active_sandbox(
        tmp_path,
        "sandbox-dirty-fail",
    )
    sandbox.requires_container_recycle = True
    provider._backend.destroy.side_effect = RuntimeError("container stop failed")

    with caplog.at_level("ERROR"):
        provider.release("sandbox-dirty-fail")

    assert "sandbox-dirty-fail" not in provider._warm_pool
    assert "sandbox-dirty-fail" not in provider._sandboxes
    assert "sandbox-dirty-fail" not in provider._sandbox_infos
    assert "Failed to recycle quarantined sandbox sandbox-dirty-fail" in caplog.text
    provider._backend.destroy.assert_called_once()
    sandbox.close.assert_called_once_with()


def test_release_swallows_close_errors(tmp_path, caplog):
    """A failure inside sandbox.close() must not break provider release()."""
    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-rel-err")
    sandbox.close.side_effect = RuntimeError("boom")

    with caplog.at_level("WARNING"):
        provider.release("sandbox-rel-err")

    assert "Error closing sandbox sandbox-rel-err during release" in caplog.text
    # Still moved to warm pool: client teardown failure must not block lifecycle.
    assert "sandbox-rel-err" in provider._warm_pool


def test_get_uses_in_memory_registry_only(tmp_path):
    """get() must stay event-loop safe by avoiding backend health checks."""
    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-dead")
    provider._backend.is_alive = MagicMock(side_effect=AssertionError("get must not call backend health checks"))

    assert provider.get("sandbox-dead") is sandbox


def test_acquire_drops_dead_cached_sandbox(tmp_path, monkeypatch):
    """acquire() must replace a stale active cache entry after its container dies."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-dead")
    provider._thread_sandboxes = {("default", "thread-dead"): "sandbox-dead"}
    provider._config = {"command_timeout": 600.0, "replicas": 3}
    provider._backend.is_alive = MagicMock(return_value=False)
    provider._backend.probe_instance = MagicMock(return_value="gone")
    provider._backend.discover = MagicMock(return_value=None)
    provider._backend.create = MagicMock(
        return_value=aio_mod.SandboxInfo(
            sandbox_id="sandbox-dead",
            sandbox_url="http://fresh-sandbox",
            container_name="deer-flow-sandbox-sandbox-dead",
        )
    )

    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_sandbox_id_for_thread", lambda _self, _thread_id, _user_id: "sandbox-dead")
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_get_extra_mounts", lambda _self, _thread_id, *, user_id=None: [])
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "get_effective_user_id", lambda: None)
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda _url, timeout=60: True)

    sandbox_id = provider.acquire("thread-dead", user_id="default")

    assert sandbox_id == "sandbox-dead"
    sandbox.close_transport.assert_called_once_with()
    provider._backend.destroy.assert_not_called()
    provider._backend.create.assert_called_once()
    assert provider._thread_sandboxes[("default", "thread-dead")] == "sandbox-dead"
    assert provider._sandboxes["sandbox-dead"].base_url == "http://fresh-sandbox"


def test_acquire_keeps_cached_sandbox_when_health_check_errors(tmp_path):
    """Transient backend health-check errors must not destroy a tracked sandbox."""
    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-transient")
    provider._thread_sandboxes = {("default", "thread-transient"): "sandbox-transient"}
    provider._backend.is_alive = MagicMock(side_effect=OSError("docker daemon busy"))

    provider._backend.probe_instance = MagicMock(return_value="unknown")

    with pytest.raises(SandboxRecoveryDeferredError):
        provider.acquire("thread-transient", user_id="default")
    assert provider.get("sandbox-transient") is None
    sandbox.close.assert_not_called()
    provider._backend.destroy.assert_not_called()
    assert provider._sandboxes["sandbox-transient"] is sandbox


def test_indeterminate_provisioner_status_only_defers_after_reported_failure(failure_recovery_lifecycle, monkeypatch):
    from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend

    provider, sandbox, _, info = failure_recovery_lifecycle
    backend = MagicMock(spec=RemoteSandboxBackend)
    backend.probe_instance.return_value = "unknown"
    provider._backend = backend
    monkeypatch.setattr(provider, "_check_tracked_sandbox_alive", lambda *_args: None)

    assert provider._check_reusable_instance(info) == (True, None)
    assert provider.get(info.sandbox_id) is sandbox
    backend.probe_instance.assert_not_called()

    provider.report_failure(SandboxInstanceRef(info.sandbox_id, sandbox), SandboxFailureEvidence.SUSPECT)
    info.requires_replacement = True
    provider._quarantine_store().mark(info)
    with pytest.raises(SandboxRecoveryDeferredError):
        provider._check_reusable_instance(info)
    backend.probe_instance.assert_called_once_with(info)
    backend.destroy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_acquire", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("pod_state", ["same-generation", "replacement", "unknown-generation"])
async def test_remote_acquire_retries_partial_crash_loop_teardown(failure_recovery_lifecycle, monkeypatch, async_acquire, pod_state):
    import requests

    from deerflow.community.aio_sandbox import remote_backend as remote_mod

    provider, _, _, old = failure_recovery_lifecycle
    provider._backend = remote_mod.RemoteSandboxBackend("http://provisioner.test")
    provider_mod = importlib.import_module(type(provider).__module__)
    monkeypatch.delattr(provider, "_check_tracked_sandbox_alive")
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(provider, "_lark_integration_active", lambda _uid: False)
    monkeypatch.setattr(provider_mod, "wait_for_sandbox_ready", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(provider_mod, "wait_for_sandbox_ready_async", AsyncMock(return_value=True))
    monkeypatch.setattr(remote_mod, "user_should_see_legacy_skills", lambda _uid: False)
    sid = old.sandbox_id
    store = provider._quarantine_store()
    generation = old.generation
    replacement = "replacement-pod"
    service_exists = True
    pod_exists = True
    deleted = []

    def response(status, payload):
        result = requests.Response()
        result.status_code = status
        result._content = json.dumps(payload).encode()
        return result

    def get(url, **_kwargs):
        if url.endswith("/presence"):
            return response(200, {"sandbox_id": sid, "exists": pod_exists, "container_id": generation})
        assert url.endswith(f"/api/sandboxes/{sid}")
        if not service_exists:
            return response(404, {})
        return response(
            200,
            {
                "sandbox_id": sid,
                "container_id": generation,
                "service_pod_uid": generation,
                "sandbox_url": old.sandbox_url,
                "status": "Running",
                "pod_ready": generation == replacement,
                "sandbox_crash_looping": generation != replacement,
                "lark_cli_broker": False,
            },
        )

    def delete(url, **_kwargs):
        nonlocal service_exists, pod_exists, generation
        assert url.endswith(f"/api/sandboxes/{sid}/recovery")
        assert _kwargs["params"] == {"pod_uid": old.generation}
        lease = provider._ownership._leases[sid]
        assert lease.owner_id == provider._owner_id and lease.destroying
        assert sid in provider._local_teardown and store.contains_generation(old)
        assert generation == old.generation
        deleted.append(generation)
        service_exists = False
        if len(deleted) == 1:
            return response(500, {"detail": "Pod deletion temporarily failed"})
        pod_exists = False
        generation = None
        return response(200, {})

    def post(url, **_kwargs):
        nonlocal generation
        assert url.endswith("/api/sandboxes")
        assert not pod_exists
        assert not store.contains_generation(old)
        generation = replacement
        return response(200, {"sandbox_id": sid, "container_id": generation, "sandbox_url": old.sandbox_url, "lark_cli_broker": False})

    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "delete", delete)
    monkeypatch.setattr(requests, "post", post)

    async def acquire():
        if async_acquire:
            return await provider.acquire_async("thread-failure-recovery", user_id="alice")
        return await asyncio.to_thread(provider.acquire, "thread-failure-recovery", user_id="alice")

    with pytest.raises(RuntimeError, match="Provisioner recovery delete failed"):
        await acquire()
    assert not service_exists and pod_exists
    assert deleted == [old.generation]
    assert provider._sandbox_infos[sid] is old
    assert provider.get(sid) is None and store.contains_generation(old)

    if pod_state == "unknown-generation":
        generation = None
        with pytest.raises(SandboxRecoveryDeferredError):
            await acquire()
        assert deleted == [old.generation]
        assert store.contains_generation(old)
    else:
        if pod_state == "replacement":
            generation = replacement
            # A successor without its Service must not be created over.
            with pytest.raises(SandboxRecoveryDeferredError):
                await acquire()
            assert deleted == [old.generation]
            service_exists = True
            monkeypatch.setattr(requests.Session, "get", lambda *a, **kw: response(200, {}))
        assert await acquire() == sid
        assert deleted == [old.generation] * (2 if pod_state == "same-generation" else 1)
        assert provider._sandbox_infos[sid].generation == replacement
        assert not store.contains_generation(old)


def test_failed_health_retirement_keeps_the_generation_fenced(failure_recovery_lifecycle):
    provider, sandbox, _, info = failure_recovery_lifecycle
    running = _observe_destroy_target(provider, info)
    provider._backend.probe_instance = MagicMock(return_value="stopped")
    provider.report_failure(SandboxInstanceRef(info.sandbox_id, sandbox), SandboxFailureEvidence.SUSPECT)
    provider._backend.destroy.side_effect = OSError("runtime unavailable")

    with pytest.raises(OSError, match="runtime unavailable"):
        provider._drop_unhealthy_sandbox(info.sandbox_id, "stopped", expected_info=info)
    assert provider.get(info.sandbox_id) is None
    assert provider._quarantine_store().contains(info)

    provider._backend.destroy.side_effect = lambda current: running.pop(current.sandbox_id)
    provider._drop_unhealthy_sandbox(info.sandbox_id, "stopped", expected_info=info)
    provider._drop_unhealthy_sandbox(info.sandbox_id, "stopped", expected_info=info)

    assert provider.get(info.sandbox_id) is None
    assert not provider._quarantine_store().contains(info)
    assert provider._backend.destroy.call_count == 2


@pytest.fixture
def apple_recovery(failure_recovery_lifecycle, monkeypatch):
    import requests

    from deerflow.community.aio_sandbox import local_backend

    provider, _, _, initial = failure_recovery_lifecycle
    provider._remove_tracked_sandbox(initial.sandbox_id)
    monkeypatch.setattr(local_backend.LocalContainerBackend, "_detect_runtime", lambda _self: "container")
    monkeypatch.setattr(local_backend, "get_free_port", lambda start_port: start_port)
    monkeypatch.setattr(local_backend, "release_port", lambda _port: None)
    provider._backend = local_backend.LocalContainerBackend(image="aio-test", base_port=18080, container_prefix="test", config_mounts=[], environment={})
    name = f"test-{initial.sandbox_id}"
    # Apple Container 1.x emits the user-selected name in both id fields.
    configuration = {
        "id": name,
        "creationDate": "2026-06-01T12:00:00Z",
    }
    entry = {"id": name, "configuration": configuration, "status": {"state": "running", "networks": []}}
    present = False
    stopped = []

    def container(cmd, **_kwargs):
        nonlocal present
        if cmd[:2] == ["container", "run"]:
            assert cmd[cmd.index("--name") + 1] == name
            present = True
            host, guest = cmd[cmd.index("-p") + 1].split(":")
            configuration["publishedPorts"] = [{"hostPort": int(host), "containerPort": int(guest), "proto": "tcp", "count": 1}]
            configuration["labels"] = dict(value.split("=", 1) for arg, value in zip(cmd, cmd[1:], strict=False) if arg == "--label")
            return subprocess.CompletedProcess(cmd, 0, name + "\n", "")
        if cmd == ["container", "stop", name]:
            assert present
            stopped.append(configuration["labels"].get("deerflow.generation"))
            present = False
            return subprocess.CompletedProcess(cmd, 0, name + "\n", "")
        assert cmd == ["container", "inspect", name]
        if not present:
            return subprocess.CompletedProcess(cmd, 1, "", f'Error: notFound: "container not found: {name}"')
        return subprocess.CompletedProcess(cmd, 0, json.dumps([entry]), "")

    monkeypatch.setattr(subprocess, "run", container)
    health = MagicMock(return_value=SimpleNamespace(status_code=200))
    monkeypatch.setattr(requests.Session, "get", health)
    info = provider._backend.create("thread-failure-recovery", initial.sandbox_id)
    return provider, info, configuration, health, stopped


def test_apple_file_operation_failure_suspends_cached_client_until_confirmed_ready(apple_recovery, monkeypatch):
    from agent_sandbox import Sandbox as RealClient

    import deerflow.community.aio_sandbox.aio_sandbox as client_module
    import deerflow.community.aio_sandbox.aio_sandbox_provider as provider_module

    provider, info, _, health, _ = apple_recovery
    clock = 100.0
    monkeypatch.setattr(provider_module, "time", SimpleNamespace(monotonic=lambda: clock, time=time.time))
    calls = []

    def route(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=b"next read")

    with httpx.Client(transport=httpx.MockTransport(route)) as http:
        monkeypatch.setattr(client_module, "AioSandboxClient", lambda **kwargs: RealClient(**{**kwargs, "httpx_client": http}))
        provider._register_created_sandbox("thread-failure-recovery", info.sandbox_id, info, user_id="alice")
        ref = provider.acquire_instance("thread-failure-recovery", user_id="alice")
        assert ref.sandbox.read_file("/mnt/user-data/workspace/report").startswith("Error:")
        assert calls == ["/v1/file/download"]
        assert provider.get_scoped(ref.sandbox_id, thread_id="thread-failure-recovery", user_id="alice") is None
        health.return_value.status_code = 503
        with pytest.raises(SandboxRecoveryDeferredError):
            provider.acquire_instance("thread-failure-recovery", user_id="alice")
        clock += 2.0
        health.return_value.status_code = 200
        recovered = provider.acquire_instance("thread-failure-recovery", user_id="alice")
        assert recovered == ref
        assert [call.args for call in health.call_args_list] == [(f"{info.sandbox_url}/v1/sandbox",)] * 2
        assert calls == ["/v1/file/download"]
        assert recovered.sandbox.read_file("/mnt/user-data/workspace/report") == "next read"
        assert calls == ["/v1/file/download"] * 2
        provider.release_instance(ref)


@pytest.mark.parametrize("during_health_request", [False, True], ids=["before-probe", "during-health-request"])
def test_apple_recovery_retires_client_on_same_name_replacement(apple_recovery, during_health_request):
    provider, info, _, health, stopped = apple_recovery
    thread = "thread-failure-recovery"
    provider._register_created_sandbox(thread, info.sandbox_id, info, user_id="alice")
    original = provider.acquire_instance(thread, user_id="alice")
    provider.report_failure(original, SandboxFailureEvidence.SUSPECT)

    # A peer recreates the container with the same name, port and creation second.
    if during_health_request:

        def replace_before_reply(*_args, **_kwargs):
            provider._backend.create(thread, info.sandbox_id)
            health.side_effect = None
            return health.return_value

        health.side_effect = replace_before_reply
    else:
        provider._backend.create(thread, info.sandbox_id)

    new = provider.acquire_instance(thread, user_id="alice")
    assert new.sandbox_id == original.sandbox_id and new.sandbox is not original.sandbox
    # Discovery always checks the new endpoint. The old probe may reach it only
    # when the peer hasn't replaced the container at the time of its first inspect.
    assert health.call_count == (2 if during_health_request else 1)
    provider.report_failure(original, SandboxFailureEvidence.GONE)
    provider.release_instance(original)
    assert provider.get(new.sandbox_id) is new.sandbox
    provider.report_failure(new, SandboxFailureEvidence.SUSPECT)
    assert provider.acquire_instance(thread, user_id="alice") == new
    assert not stopped


def test_apple_recovery_defers_without_generation_evidence(apple_recovery):
    provider, info, configuration, health, stopped = apple_recovery
    thread = "thread-failure-recovery"
    provider._register_created_sandbox(thread, info.sandbox_id, info, user_id="alice")
    original = provider.acquire_instance(thread, user_id="alice")
    provider.report_failure(original, SandboxFailureEvidence.SUSPECT)

    configuration["labels"] = {}
    with pytest.raises(SandboxRecoveryDeferredError):
        provider.acquire_instance(thread, user_id="alice")
    assert provider.get(original.sandbox_id) is None
    health.assert_not_called()
    assert not stopped


def test_apple_quarantine_allows_discovery_of_same_name_replacement(apple_recovery):
    provider, old, _, _, stopped = apple_recovery
    thread = "thread-failure-recovery"
    provider._quarantine_store().mark(old)
    replacement = provider._backend.create(thread, old.sandbox_id)

    ref = provider.acquire_instance(thread, user_id="alice")
    assert provider._sandbox_infos[ref.sandbox_id].apple_generation == replacement.apple_generation
    assert not stopped


@pytest.mark.parametrize("legacy_record", ["name", "unknown"])
@pytest.mark.parametrize("discoverable", [True, False], ids=["discovery", "retry"])
def test_apple_legacy_quarantine_never_authorizes_stop(apple_recovery, legacy_record, discoverable):
    from deerflow.community.aio_sandbox.aio_sandbox_provider import SandboxPolicyReplacementDeferredError

    provider, current, configuration, _, stopped = apple_recovery
    store = provider._quarantine_store()
    legacy = type(current)(current.sandbox_id, "", container_id=current.container_name if legacy_record == "name" else None)
    store.mark(legacy)
    if not discoverable:
        configuration["publishedPorts"] = []  # No usable endpoint. Creation retries the persisted cleanup.

    error = SandboxPolicyReplacementDeferredError if discoverable else SandboxRecoveryDeferredError
    with pytest.raises(error):
        provider.acquire_instance("thread-failure-recovery", user_id="alice")
    assert not stopped
    assert store.contains(current) and store.contains(legacy)
    assert provider.get(current.sandbox_id) is None


@pytest.mark.parametrize("discoverable", [True, False], ids=["discovery", "retry"])
def test_apple_quarantine_recycles_exact_labeled_generation(apple_recovery, monkeypatch, discoverable):
    provider, current, configuration, _, stopped = apple_recovery
    store = provider._quarantine_store()
    store.mark(current)
    monkeypatch.setattr(provider, "_get_extra_mounts", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(type(provider), "_lark_integration_active", staticmethod(lambda *_args: False))
    if not discoverable:
        configuration["publishedPorts"] = []

    ref = provider.acquire_instance("thread-failure-recovery", user_id="alice")
    assert stopped == [current.apple_generation]
    assert not store.contains(current)
    assert provider._sandbox_infos[ref.sandbox_id].apple_generation != current.apple_generation


def test_new_failure_during_ready_probe_is_preserved(failure_recovery_lifecycle):
    provider, sandbox, _, info = failure_recovery_lifecycle
    ref = SandboxInstanceRef(info.sandbox_id, sandbox)
    provider.report_failure(ref, SandboxFailureEvidence.SUSPECT)

    def fail_again(_info):
        provider.report_failure(ref, SandboxFailureEvidence.SUSPECT)
        return "ready"

    provider._backend.probe_instance = MagicMock(side_effect=fail_again)
    with pytest.raises(SandboxRecoveryDeferredError):
        provider.acquire_instance("thread-failure-recovery", user_id="alice")
    provider._backend.probe_instance.assert_called_once_with(info)
    assert provider.get(ref.sandbox_id) is None
    assert provider._sandbox_infos[ref.sandbox_id] is info


@pytest.mark.anyio
async def test_unknown_recovery_probe_is_throttled_and_off_loop(failure_recovery_lifecycle, monkeypatch):
    import deerflow.community.aio_sandbox.aio_sandbox_provider as provider_module

    clock = [100.0]
    monkeypatch.setattr(provider_module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    provider, sandbox, _, info = failure_recovery_lifecycle
    ref = SandboxInstanceRef(info.sandbox_id, sandbox)
    loop_thread = threading.get_ident()
    workers = []

    def probe(_info):
        workers.append(threading.get_ident())
        return "unknown"

    provider._backend.probe_instance = probe
    provider.report_failure(ref, SandboxFailureEvidence.SUSPECT)
    provider.release_instance(ref)
    for _ in range(2):
        with pytest.raises(SandboxRecoveryDeferredError):
            await provider.acquire_instance_async("thread-failure-recovery", user_id="alice")
    assert len(workers) == 1 and workers[0] != loop_thread
    assert provider._sandboxes[ref.sandbox_id] is sandbox
    assert not provider._warm_pool
    provider._backend.destroy.assert_not_called()
    clock[0] += 2.0
    provider._backend.probe_instance = MagicMock(return_value="ready")
    assert await provider.acquire_instance_async("thread-failure-recovery", user_id="alice") == ref
    provider._backend.probe_instance.assert_called_once_with(info)


def test_replacement_rejects_late_failure_and_exact_release(failure_recovery_lifecycle):
    provider, sandbox, _, info = failure_recovery_lifecycle
    old = SandboxInstanceRef(info.sandbox_id, sandbox)
    provider.report_failure(old, SandboxFailureEvidence.SUSPECT)
    provider._backend.probe_instance = MagicMock(side_effect=["stopped", "replaced"])
    replacement = type(info)(info.sandbox_id, info.sandbox_url, container_id="second-generation")
    provider._backend.discover = MagicMock(return_value=replacement)
    new = provider.acquire_instance("thread-failure-recovery", user_id="alice")
    assert new.sandbox_id == old.sandbox_id and new.sandbox is not old.sandbox
    provider._backend.destroy.assert_not_called()
    provider._backend.retire_replaced_instance.assert_called_once_with(info)
    provider.report_failure(old, SandboxFailureEvidence.GONE)
    provider.release_instance(old)
    assert provider.get(new.sandbox_id) is new.sandbox
    provider.release_instance(new)
    assert provider._warm_pool[new.sandbox_id][0] is replacement


@pytest.mark.parametrize("after_drain", ["incompatible", "ready"])
def test_incompatible_runtime_waits_for_existing_holders_then_replaces_it(failure_recovery_lifecycle, monkeypatch, after_drain):
    import deerflow.community.aio_sandbox.aio_sandbox_provider as provider_module
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider, sandbox, _, info = failure_recovery_lifecycle
    manager = get_sandbox_lease_manager(provider)
    manager.retain("holding", info.sandbox_id, thread_id="thread-failure-recovery", user_id="alice")
    old = SandboxInstanceRef(info.sandbox_id, sandbox)
    provider.report_failure(old, SandboxFailureEvidence.SUSPECT)
    clock = [10.0]
    monkeypatch.setattr(provider_module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    running = _observe_destroy_target(provider, info)
    provider._backend.probe_instance = MagicMock(return_value="incompatible")
    provider._backend.destroy.side_effect = lambda observed: running.pop(observed.sandbox_id)
    with pytest.raises(SandboxRecoveryDeferredError):
        provider.acquire_instance("thread-failure-recovery", user_id="alice")
    provider._backend.destroy.assert_not_called()
    assert provider.get(info.sandbox_id) is None
    manager.release("holding")
    provider._backend.probe_instance.return_value = after_drain
    replacement = type(info)(info.sandbox_id, info.sandbox_url, container_id="new")
    provider._backend.discover = MagicMock(return_value=replacement)
    clock[0] += 2.0
    new = provider.acquire_instance("thread-failure-recovery", user_id="alice")
    assert new.sandbox is not old.sandbox
    provider._backend.destroy.assert_called_once_with(info)


def test_shutdown_can_retry_unknown_recovery_after_runtime_disappears(failure_recovery_lifecycle):
    provider, sandbox, _, info = failure_recovery_lifecycle
    provider.report_failure(SandboxInstanceRef(info.sandbox_id, sandbox), SandboxFailureEvidence.SUSPECT)
    provider._backend.probe_instance = MagicMock(side_effect=["unknown", "gone"])
    with pytest.raises(RuntimeError, match="shutdown"):
        provider.shutdown()
    assert provider._sandbox_infos[info.sandbox_id] is info
    provider._backend.destroy.assert_not_called()
    provider.shutdown()
    assert not provider._sandbox_infos
    provider._backend.complete_absent_teardown.assert_called_once_with(info.sandbox_id)


def test_concurrent_recovery_delivers_one_replacement(failure_recovery_lifecycle):
    provider, sandbox, _, info = failure_recovery_lifecycle
    old = SandboxInstanceRef(info.sandbox_id, sandbox)
    replacement = type(info)(info.sandbox_id, info.sandbox_url, container_id="second")
    provider._backend.discover = MagicMock(return_value=replacement)
    provider._backend.probe_instance = MagicMock(return_value="replaced")
    barrier = threading.Barrier(2, timeout=5)

    def reacquire():
        provider.report_failure(old, SandboxFailureEvidence.SUSPECT)
        barrier.wait()
        return provider.acquire_instance("thread-failure-recovery", user_id="alice")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(reacquire) for _ in range(2)]
        first, second = [future.result(timeout=10) for future in futures]
    assert first == second and first.sandbox is not old.sandbox
    provider._backend.retire_replaced_instance.assert_called_once_with(info)
    provider._backend.discover.assert_called_once_with(info.sandbox_id)


def test_submitted_pty_disconnect_allows_same_execution_to_reacquire(failure_recovery_lifecycle):
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider, sandbox, shell, info = failure_recovery_lifecycle
    sandbox._on_failure = provider._on_client_failure
    manager = get_sandbox_lease_manager(provider)
    old = manager.acquire_ref("same-run", "thread-failure-recovery", user_id="alice")
    shell.exec_command.side_effect = httpx.ReadError("lost accepted command response")
    result = old.sandbox.execute_command("generate-report")
    assert "unknown" in result and old.sandbox.requires_container_recycle
    assert provider.get(old.sandbox_id) is None
    provider._backend.probe_instance = MagicMock(return_value="ready")
    running = _observe_destroy_target(provider, info)
    replacement = type(info)(info.sandbox_id, info.sandbox_url, container_id="new")
    provider._backend.destroy.side_effect = lambda observed: running.pop(observed.sandbox_id)
    provider._backend.discover = MagicMock(return_value=replacement)
    new = manager.reuse_or_acquire_ref("same-run", old.sandbox_id, thread_id="thread-failure-recovery", user_id="alice")
    assert new.sandbox_id == old.sandbox_id and new.sandbox is not old.sandbox
    shell.exec_command.assert_called_once()
    provider._backend.destroy.assert_called_once_with(info)
    manager.release("same-run", expected_ref=old)
    assert manager.binding_for("same-run") == new.sandbox_id
    manager.release("same-run", expected_ref=new)


def test_failed_quarantine_write_can_be_retried_on_exact_release(failure_recovery_lifecycle, monkeypatch):
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider, sandbox, shell, info = failure_recovery_lifecycle
    sandbox._on_failure = provider._on_client_failure
    manager = get_sandbox_lease_manager(provider)
    ref = manager.acquire_ref("same-run", "thread-failure-recovery", user_id="alice")
    shell.exec_command.side_effect = httpx.ReadError("lost accepted command response")
    assert "unknown" in ref.sandbox.execute_command("generate-report")
    quarantine = provider._quarantine_store()
    real_mark = quarantine.mark
    attempts = []

    def flaky_mark(observed):
        attempts.append(observed)
        if len(attempts) == 1:
            raise OSError("disk temporarily unavailable")
        real_mark(observed)

    monkeypatch.setattr(quarantine, "mark", flaky_mark)
    with pytest.raises(OSError, match="temporarily unavailable"):
        manager.release("same-run", expected_ref=ref)
    manager.release("same-run", expected_ref=ref)
    assert attempts == [info, info]
    assert quarantine.contains(info)
    shell.exec_command.assert_called_once()


@pytest.mark.parametrize("status", ["incompatible", "replaced"])
def test_recovery_waits_for_unleased_sdk_operation_before_retiring(failure_recovery_lifecycle, monkeypatch, status):
    import deerflow.community.aio_sandbox.aio_sandbox_provider as provider_module

    provider, sandbox, shell, info = failure_recovery_lifecycle
    clock = [10.0]
    monkeypatch.setattr(provider_module, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    entered, finish = threading.Event(), threading.Event()

    def execute(**_kwargs):
        entered.set()
        assert finish.wait(timeout=5)
        return SimpleNamespace(data=SimpleNamespace(output="finished", exit_code=0, status="completed"))

    shell.exec_command.side_effect = execute
    provider._backend.probe_instance = MagicMock(return_value=status)
    running = _observe_destroy_target(provider, info)
    provider._backend.destroy.side_effect = lambda observed: running.pop(observed.sandbox_id)
    replacement = type(info)(info.sandbox_id, info.sandbox_url, container_id="new")
    provider._backend.discover = MagicMock(return_value=replacement)
    with ThreadPoolExecutor(max_workers=1) as pool:
        operation = pool.submit(sandbox.execute_command, "generate-report")
        try:
            assert entered.wait(timeout=5)
            provider.report_failure(SandboxInstanceRef(info.sandbox_id, sandbox), SandboxFailureEvidence.SUSPECT)
            with pytest.raises(SandboxRecoveryDeferredError):
                provider.acquire_instance("thread-failure-recovery", user_id="alice")
            provider._backend.destroy.assert_not_called()
            provider._backend.retire_replaced_instance.assert_not_called()
            assert provider._sandboxes[info.sandbox_id] is sandbox
        finally:
            finish.set()
        assert operation.result(timeout=5) == "finished"
    clock[0] += 2.0
    new = provider.acquire_instance("thread-failure-recovery", user_id="alice")
    assert new.sandbox is not sandbox
    shell.exec_command.assert_called_once()


def test_drop_unhealthy_sandbox_skips_recreated_entry(tmp_path):
    """A stale health-check result must not delete a newly registered sandbox."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = aio_mod.threading.Lock()
    provider._warm_pool = {}
    provider._last_activity = {"sandbox-toctou": 1.0}
    provider._thread_sandboxes = {("default", "thread-toctou"): "sandbox-toctou"}
    old_info = aio_mod.SandboxInfo(sandbox_id="sandbox-toctou", sandbox_url="http://old-sandbox")
    new_info = aio_mod.SandboxInfo(sandbox_id="sandbox-toctou", sandbox_url="http://new-sandbox")
    new_sandbox = MagicMock()
    provider._sandbox_infos = {"sandbox-toctou": new_info}
    provider._sandboxes = {"sandbox-toctou": new_sandbox}
    provider._backend = SimpleNamespace(destroy=MagicMock())

    provider._drop_unhealthy_sandbox("sandbox-toctou", "stale health check", expected_info=old_info)

    new_sandbox.close.assert_not_called()
    provider._backend.destroy.assert_not_called()
    assert provider._sandbox_infos["sandbox-toctou"] is new_info
    assert provider._sandboxes["sandbox-toctou"] is new_sandbox
    assert provider._thread_sandboxes == {("default", "thread-toctou"): "sandbox-toctou"}


def test_acquire_skips_dead_warm_pool_sandbox(tmp_path, monkeypatch):
    """acquire() must create a fresh sandbox when the warm-pool entry died."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = aio_mod.threading.Lock()
    provider._sandboxes = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._warm_pool = {
        "sandbox-warm-dead": (
            aio_mod.SandboxInfo(
                sandbox_id="sandbox-warm-dead",
                sandbox_url="http://stale-sandbox",
                container_name="deer-flow-sandbox-sandbox-warm-dead",
            ),
            0.0,
        )
    }
    provider._config = {"command_timeout": 600.0, "replicas": 3}
    provider._backend = SimpleNamespace(
        is_alive=MagicMock(return_value=False),
        probe_instance=MagicMock(return_value="gone"),
        complete_absent_teardown=MagicMock(),
        destroy=MagicMock(),
        discover=MagicMock(return_value=None),
        create=MagicMock(
            return_value=aio_mod.SandboxInfo(
                sandbox_id="sandbox-warm-dead",
                sandbox_url="http://fresh-sandbox",
                container_name="deer-flow-sandbox-sandbox-warm-dead",
            )
        ),
    )

    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_sandbox_id_for_thread", lambda _self, _thread_id, _user_id: "sandbox-warm-dead")
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_get_extra_mounts", lambda _self, _thread_id, *, user_id=None: [])
    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(aio_mod, "get_effective_user_id", lambda: None)
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda _url, timeout=60: True)

    sandbox_id = provider.acquire("thread-warm-dead", user_id="default")

    assert sandbox_id == "sandbox-warm-dead"
    provider._backend.destroy.assert_not_called()
    provider._backend.create.assert_called_once()
    assert provider._warm_pool == {}
    assert provider._thread_sandboxes[("default", "thread-warm-dead")] == "sandbox-warm-dead"
    assert provider._sandboxes["sandbox-warm-dead"].base_url == "http://fresh-sandbox"


def test_destroy_swallows_close_errors_and_still_destroys_backend(tmp_path, caplog):
    """A failure in sandbox.close() must not skip backend container destruction."""
    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "sandbox-dest-err")
    sandbox.close.side_effect = RuntimeError("boom")

    with caplog.at_level("WARNING"):
        provider.destroy("sandbox-dest-err")

    assert "Error closing sandbox sandbox-dest-err during destroy" in caplog.text
    provider._backend.destroy.assert_called_once()


def _observe_destroy_target(provider, info):
    running = {info.sandbox_id: info}
    provider._backend.is_absent = MagicMock(side_effect=lambda sid: sid not in running)
    provider._backend.inspect_runtime = MagicMock(side_effect=running.get)
    provider._backend.complete_absent_teardown = MagicMock()
    return running


@pytest.fixture
def docker_recovery(failure_recovery_lifecycle, monkeypatch):
    """Keep Docker authoritative while the live AIO endpoint times out."""
    import requests

    from deerflow.community.aio_sandbox.local_backend import LocalContainerBackend

    provider, client, _, info = failure_recovery_lifecycle
    monkeypatch.setattr(LocalContainerBackend, "_detect_runtime", lambda _self: "docker")
    backend = LocalContainerBackend(image="aio-test", base_port=8080, container_prefix="test", config_mounts=[], environment={})
    provider._backend = backend
    info.container_id = "a" * 64
    info.container_name = f"test-{info.sandbox_id}"
    containers = {info.container_id: info.sandbox_id}
    stop = MagicMock(side_effect=containers.pop)

    def docker(cmd, **_kwargs):
        if cmd[:2] == ["docker", "stop"]:
            stop(cmd[2])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["docker", "network", "inspect"]:
            return subprocess.CompletedProcess(cmd, 1, "[]", f"Error: network {cmd[3]} not found")
        by_id = cmd[:3] == ["docker", "container", "inspect"]
        assert by_id or cmd[:2] == ["docker", "inspect"], cmd
        names = cmd[3:] if by_id else cmd[2:]
        entries = []
        for container_id, sandbox_id in containers.items():
            name = f"test-{sandbox_id}"
            if (container_id if by_id else name) in names:
                entries.append({"Id": container_id, "Name": f"/{name}", "State": {"Status": "running"}, "Config": {"Labels": {}}})
        found = {entry["Id"] if by_id else entry["Name"][1:] for entry in entries}
        missing = set(names) - found
        errors = "\n".join(f"Error: No such container: {name}" for name in missing)
        return subprocess.CompletedProcess(cmd, int(bool(missing)), json.dumps(entries), errors)

    monkeypatch.setattr(subprocess, "run", docker)
    health_get = MagicMock(side_effect=requests.ReadTimeout("AIO endpoint timeout"))
    monkeypatch.setattr(requests.Session, "get", health_get)
    assert backend.probe_instance(info) == "unknown"
    assert health_get.call_args.args == (f"{info.sandbox_url}/v1/sandbox",)
    provider.report_failure(SandboxInstanceRef(info.sandbox_id, client), SandboxFailureEvidence.SUSPECT)
    yield provider, info, containers, stop
    health_get.assert_called_once()  # Teardown must not wait on the timed-out AIO API.


def test_docker_destroy_after_health_timeout(docker_recovery):
    provider, info, containers, stop = docker_recovery
    assert provider.destroy(info.sandbox_id)
    stop.assert_called_once_with(info.container_id)
    assert not containers and not provider._sandbox_infos
    assert not provider._quarantine_store().pending_teardowns()


def test_docker_shutdown_after_health_timeout_cleans_active_and_warm(docker_recovery):
    provider, active, containers, stop = docker_recovery
    warm = type(active)("warm", "http://warm", container_id="b" * 64)
    warm.pending_recovery = active.pending_recovery
    provider._warm_pool[warm.sandbox_id] = (warm, time.monotonic())
    containers[warm.container_id] = warm.sandbox_id

    provider.shutdown()
    assert {call.args[0] for call in stop.call_args_list} == {active.container_id, warm.container_id}
    assert not containers and not provider._sandboxes and not provider._warm_pool
    assert not provider._quarantine_store().pending_teardowns()


def test_docker_shutdown_drains_then_detaches_peer_owned_client(docker_recovery, failure_recovery_lifecycle, monkeypatch):
    provider, info, containers, stop = docker_recovery
    _, client, shell, _ = failure_recovery_lifecycle
    claim = MagicMock(return_value=False)
    monkeypatch.setattr(provider._ownership, "claim", claim)
    monkeypatch.setattr(provider._ownership, "owner", lambda _sid: "other-worker")

    with client._admit_operation() as admitted:
        assert admitted
        with pytest.raises(RuntimeError, match="shutdown"):
            provider.shutdown()
        assert provider._sandboxes[info.sandbox_id] is client
        claim.assert_not_called()
    provider.shutdown()
    claim.assert_called_once_with(info.sandbox_id, for_destroy=False)
    assert not provider._sandboxes
    with pytest.raises(SandboxRecoveryDeferredError):
        client.execute_command("late command")
    shell.exec_command.assert_not_called()
    stop.assert_not_called()
    assert containers == {info.container_id: info.sandbox_id}
    assert not provider._quarantine_store().pending_teardowns()


@pytest.mark.parametrize("lifecycle", ["destroy", "shutdown"])
def test_docker_retry_after_lost_stop_reply_preserves_replacement(docker_recovery, lifecycle):
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider, old, containers, stop = docker_recovery
    store = provider._quarantine_store()
    sid = old.sandbox_id

    def stop_then_lose_reply(container_id):
        (record,) = store.pending_teardowns(sid)
        assert record.container_id == container_id and record.resources_captured
        containers.pop(container_id)
        raise subprocess.TimeoutExpired(["docker", "stop", container_id], 120)

    stop.side_effect = stop_then_lose_reply
    if lifecycle == "shutdown":
        with pytest.raises(RuntimeError, match="shutdown"):
            provider.shutdown()
    else:
        with pytest.raises(SandboxRecoveryDeferredError):
            provider.destroy(sid)

    assert not containers and len(store.pending_teardowns(sid)) == 1
    new = type(old)(sid, "http://replacement", container_id="b" * 64)
    containers[new.container_id] = sid
    if lifecycle == "shutdown":
        # Another owner can create B after the closing provider detached A.
        provider.shutdown()
    else:
        provider._register_discovered_sandbox("thread-failure-recovery", new, user_id="alice")
        manager = get_sandbox_lease_manager(provider)
        manager.retain("running-on-B", sid, thread_id="thread-failure-recovery", user_id="alice", release_on_last=False)
        client = provider.get(sid)
        assert client is not None
        lease = provider._ownership._leases[sid]
        assert provider.destroy(sid)  # No ID: the outstanding intent identifies A.
        assert not store.pending_teardowns(sid)
        assert provider.destroy(sid, expected_container_id=old.container_id)
        assert provider.get(sid) is client
        assert provider._ownership._leases[sid] is lease
        assert manager.binding_for("running-on-B") == sid
        manager.release("running-on-B")
    stop.assert_called_once_with(old.container_id)
    assert containers == {new.container_id: sid}
    assert not store.pending_teardowns(sid)


@pytest.mark.parametrize("physical_id", [None, "a" * 12])
def test_docker_destroy_without_full_tracked_id_defers(docker_recovery, physical_id):
    provider, info, containers, stop = docker_recovery
    old_id = info.container_id
    info.container_id = physical_id
    with pytest.raises(SandboxRecoveryDeferredError):
        provider.destroy(info.sandbox_id)
    stop.assert_not_called()
    assert provider._sandbox_infos[info.sandbox_id] is info
    assert containers == {old_id: info.sandbox_id}


def test_docker_destroy_with_multiple_saved_targets_requires_expected_id(docker_recovery):
    from deerflow.community.aio_sandbox.quarantine import DockerTeardownTarget

    provider, active, containers, stop = docker_recovery
    store = provider._quarantine_store()
    old = DockerTeardownTarget(active.sandbox_id, "c" * 64, resources_captured=True)
    current = DockerTeardownTarget(active.sandbox_id, active.container_id, resources_captured=True)
    store.save_teardown(old)
    store.save_teardown(current)

    with pytest.raises(SandboxRecoveryDeferredError):
        provider.destroy(active.sandbox_id)
    assert set(store.pending_teardowns(active.sandbox_id)) == {old, current}
    assert provider.destroy(active.sandbox_id, expected_container_id=old.container_id)
    assert store.pending_teardowns(active.sandbox_id) == [current]
    stop.assert_not_called()
    assert containers == {active.container_id: active.sandbox_id}


def test_docker_destroy_waits_for_direct_operation(docker_recovery, failure_recovery_lifecycle):
    provider, info, containers, stop = docker_recovery
    _, client, shell, _ = failure_recovery_lifecycle
    started, finish = threading.Event(), threading.Event()

    def execute(**_kwargs):
        started.set()
        assert finish.wait(timeout=5)
        return SimpleNamespace(data=SimpleNamespace(output="finished", exit_code=0, status="completed"))

    shell.exec_command.side_effect = execute
    assert provider._ownership.take(info.sandbox_id)
    with ThreadPoolExecutor(max_workers=1) as pool:
        operation = pool.submit(client.execute_command, "generate-report")
        try:
            assert started.wait(timeout=5)
            assert provider.destroy(info.sandbox_id) is False
            assert provider._ownership.owner(info.sandbox_id) == provider._owner_id
            assert provider._sandboxes[info.sandbox_id] is client
            stop.assert_not_called()
        finally:
            finish.set()
        assert operation.result(timeout=5) == "finished"
    assert provider.destroy(info.sandbox_id)
    assert not containers
    shell.exec_command.assert_called_once()


def test_docker_destroy_keeps_ownership_when_first_record_cannot_be_saved(docker_recovery, monkeypatch):
    provider, info, containers, stop = docker_recovery
    sid = info.sandbox_id
    client = provider._sandboxes[sid]
    assert provider._ownership.take(sid)
    store = provider._quarantine_store()
    with monkeypatch.context() as patcher:
        failed_write = MagicMock(side_effect=OSError("disk full"))
        patcher.setattr(store, "save_teardown", failed_write)
        with pytest.raises(SandboxRecoveryDeferredError):
            provider.destroy(sid)
        failed_write.assert_called_once()
    assert provider._sandbox_infos[sid] is info
    assert provider._ownership.owner(sid) == provider._owner_id
    assert not store.pending_teardowns(sid)
    stop.assert_not_called()
    assert client.execute_command("printf retained") == "next-turn"
    assert provider.destroy(sid)
    assert not containers


def test_docker_destroy_fences_client_when_teardown_lease_is_refused_after_save(docker_recovery, failure_recovery_lifecycle, monkeypatch):
    provider, info, containers, stop = docker_recovery
    _, client, shell, _ = failure_recovery_lifecycle
    sid = info.sandbox_id
    claim = provider._ownership.claim

    def refuse_teardown(sandbox_id, *, for_destroy=False):
        if for_destroy:
            (saved,) = provider._quarantine_store().pending_teardowns(sid)
            assert saved.container_id == info.container_id
            return False
        return claim(sandbox_id)

    with monkeypatch.context() as patcher:
        patched_claim = MagicMock(side_effect=refuse_teardown)
        patcher.setattr(provider._ownership, "claim", patched_claim)
        assert provider.destroy(sid) is False
        patched_claim.assert_any_call(sid, for_destroy=True)
    assert sid not in provider._sandboxes
    with pytest.raises(SandboxRecoveryDeferredError):
        client.execute_command("late command")
    shell.exec_command.assert_not_called()
    stop.assert_not_called()
    assert containers == {info.container_id: sid}
    assert provider.destroy(sid)
    stop.assert_called_once_with(info.container_id)
    assert not containers


@pytest.mark.parametrize("retry", ["destroy", "shutdown"])
def test_docker_restart_can_finish_saved_teardown(tmp_path, docker_recovery, retry):
    provider, old, containers, stop = docker_recovery
    stop.side_effect = OSError("Docker unavailable")
    with pytest.raises(SandboxRecoveryDeferredError):
        provider.destroy(old.sandbox_id)
    assert containers == {old.container_id: old.sandbox_id}

    fresh, _, _ = _make_provider_with_active_sandbox(tmp_path, old.sandbox_id)
    fresh._remove_tracked_sandbox(old.sandbox_id)
    fresh._backend = provider._backend
    stop.side_effect = containers.pop
    try:
        if retry == "destroy":
            assert fresh.destroy(old.sandbox_id)
        else:
            fresh.shutdown()
        assert not containers and not fresh._quarantine_store().pending_teardowns()
        assert [call.args for call in stop.call_args_list] == [(old.container_id,), (old.container_id,)]
    finally:
        fresh.reset()


def test_destroy_failure_keeps_durable_runtime_target_for_cleanup_retry(tmp_path):
    provider, sandbox, _ = _make_provider_with_active_sandbox(tmp_path, "retry-stop")
    info = provider._sandbox_infos["retry-stop"]
    info.container_id = "generation-one"
    running = _observe_destroy_target(provider, info)

    def stop(target):
        if provider._backend.destroy.call_count == 1:
            raise RuntimeError("stop failed")
        running.pop(target.sandbox_id)

    provider._backend.destroy.side_effect = stop
    try:
        with pytest.raises(RuntimeError, match="stop failed"):
            provider.destroy(info.sandbox_id)
        assert provider._quarantine_store().contains(info)
        assert info.sandbox_id not in provider._sandboxes
        sandbox.close.assert_called_once()
        assert provider.destroy(info.sandbox_id) is True
        assert provider._backend.destroy.call_count == 2
        assert all(call.args[0] is info for call in provider._backend.destroy.call_args_list)
        assert info.sandbox_id not in provider._sandboxes
        assert info.sandbox_id not in provider._sandbox_infos
        assert not provider._quarantine_store().contains(info)
        sandbox.close.assert_called_once()
    finally:
        provider.reset()


def test_destroy_repeated_failure_never_turns_into_false_success(tmp_path):
    provider, _, _ = _make_provider_with_active_sandbox(tmp_path, "still-running")
    _observe_destroy_target(provider, provider._sandbox_infos["still-running"])
    provider._backend.destroy.side_effect = RuntimeError("stop still failing")
    try:
        for _ in range(2):
            with pytest.raises(RuntimeError, match="stop still failing"):
                provider.destroy("still-running")
        assert provider._backend.destroy.call_count == 2
    finally:
        provider.reset()


def test_destroy_retry_preserves_a_different_runtime_generation(tmp_path):
    provider, _, module = _make_provider_with_active_sandbox(tmp_path, "replacement")
    old = provider._sandbox_infos["replacement"]
    old.container_id = "old-generation"
    running = _observe_destroy_target(provider, old)
    provider._backend.destroy.side_effect = RuntimeError("stop failed")
    try:
        with pytest.raises(RuntimeError, match="stop failed"):
            provider.destroy("replacement")
        new = module.SandboxInfo("replacement", "http://new", container_id="new-generation")
        running["replacement"] = new
        for _ in range(2):
            assert provider.destroy("replacement") is False
        assert provider._backend.destroy.call_count == 1
        assert running["replacement"] is new
        assert provider._quarantine_store().contains(old)
        assert not provider._quarantine_store().contains(new)
    finally:
        provider.reset()


@pytest.mark.parametrize("admission", ["discovery", "orphan-adoption"])
@pytest.mark.parametrize("via_lease", [False, True], ids=["provider", "lease-manager"])
def test_failed_destroy_allows_replacement_acquisition(failure_recovery_lifecycle, admission, via_lease):
    from deerflow.sandbox.lease import SandboxLeaseManager

    provider, _, _, old = failure_recovery_lifecycle
    running = _observe_destroy_target(provider, old)
    provider._backend.destroy.side_effect = RuntimeError("stop failed")
    with pytest.raises(RuntimeError, match="stop failed"):
        provider.destroy(old.sandbox_id)

    replacement = type(old)(old.sandbox_id, old.sandbox_url, container_id="replacement-generation")
    running[old.sandbox_id] = replacement
    provider._backend.discover = MagicMock(return_value=replacement)
    provider._backend.list_running = MagicMock(return_value=[replacement])
    if admission == "orphan-adoption":
        provider._reconcile_orphans()
        assert provider._warm_pool[old.sandbox_id][0] is replacement

    manager = SandboxLeaseManager(provider)
    try:
        if via_lease:
            acquired = manager.acquire("new-execution", "thread-failure-recovery", user_id="alice")
        else:
            acquired = provider.acquire("thread-failure-recovery", user_id="alice")
        assert acquired == old.sandbox_id
        assert provider._sandbox_infos[acquired] is replacement
        assert provider.get(acquired) is not None
        assert provider.get_scoped(acquired, thread_id="thread-failure-recovery", user_id="alice") is not None
        assert acquired not in provider._cleanup_retry_ids
        assert provider._quarantine_store().contains(old)
        assert not provider._quarantine_store().contains(replacement)
        provider._backend.destroy.assert_called_once_with(old)

        if via_lease:
            manager.release("new-execution")
            reacquired = manager.acquire("next-execution", "thread-failure-recovery", user_id="alice")
        else:
            provider.release(acquired)
            reacquired = provider.acquire("thread-failure-recovery", user_id="alice")
        assert reacquired == acquired
        assert provider.get(reacquired) is not None
        assert provider._sandbox_infos[reacquired] is replacement
        provider._backend.destroy.assert_called_once_with(old)
    finally:
        manager.close()


@pytest.mark.parametrize("generation", ["container-generation-1", None], ids=["quarantined", "unknown"])
def test_warm_reclaim_keeps_failed_stop_fence_for_unsafe_generation(failure_recovery_lifecycle, generation):
    provider, _, _, old = failure_recovery_lifecycle
    _observe_destroy_target(provider, old)
    provider._backend.destroy.side_effect = RuntimeError("stop failed")
    with pytest.raises(RuntimeError, match="stop failed"):
        provider.destroy(old.sandbox_id)
    candidate = type(old)(old.sandbox_id, old.sandbox_url, container_id=generation)
    provider._warm_pool[old.sandbox_id] = (candidate, time.monotonic())
    provider._warm_pool_identity[old.sandbox_id] = None
    provider_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")

    with pytest.raises(provider_mod.SandboxPolicyReplacementDeferredError):
        provider._reclaim_warm_pool_sandbox("thread-failure-recovery", old.sandbox_id, user_id="alice")

    assert old.sandbox_id in provider._cleanup_retry_ids
    assert provider._quarantine_store().contains(candidate)
    assert provider.get(old.sandbox_id) is None
    assert old.sandbox_id not in provider._sandboxes


@pytest.mark.parametrize("generation", ["container-generation-1", None], ids=["quarantined", "unknown"])
def test_warm_reclaim_does_not_clear_fence_if_entry_changes(failure_recovery_lifecycle, monkeypatch, generation):
    provider, _, _, old = failure_recovery_lifecycle
    _observe_destroy_target(provider, old)
    provider._backend.destroy.side_effect = RuntimeError("stop failed")
    with pytest.raises(RuntimeError, match="stop failed"):
        provider.destroy(old.sandbox_id)
    replacement = type(old)(old.sandbox_id, old.sandbox_url, container_id="replacement-generation")
    provider._backend.list_running = MagicMock(return_value=[replacement])
    provider._reconcile_orphans()
    assert provider._warm_pool[old.sandbox_id][0] is replacement
    unvalidated = type(old)(old.sandbox_id, old.sandbox_url, container_id=generation)
    publish = provider._publish_ownership

    def swap_during_publish(sandbox_id):
        publish(sandbox_id)
        with provider._lock:
            provider._warm_pool[sandbox_id] = (unvalidated, time.monotonic())

    monkeypatch.setattr(provider, "_publish_ownership", swap_during_publish)
    assert provider._reclaim_warm_pool_sandbox("thread-failure-recovery", old.sandbox_id, user_id="alice") is None
    assert provider._warm_pool[old.sandbox_id][0] is unvalidated
    assert old.sandbox_id in provider._cleanup_retry_ids
    assert provider._quarantine_store().contains(unvalidated)
    assert provider.get(old.sandbox_id) is None
    assert old.sandbox_id not in provider._sandboxes


def test_failed_destroy_record_write_blocks_cached_reuse_until_retry(tmp_path, monkeypatch):
    provider, client, _ = _make_provider_with_active_sandbox(tmp_path, "record-write")
    info = provider._sandbox_infos["record-write"]
    info.container_id = "generation-one"
    provider._thread_sandboxes[("alice", "thread")] = info.sandbox_id
    provider._active_sandbox_identity[info.sandbox_id] = ("alice", "thread")
    running = _observe_destroy_target(provider, info)

    def stop(target):
        if provider._backend.destroy.call_count == 1:
            raise RuntimeError("stop failed")
        running.pop(target.sandbox_id)

    provider._backend.destroy.side_effect = stop
    store = provider._quarantine_store()
    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(store, "mark", MagicMock(side_effect=PermissionError("record unavailable")))
            with pytest.raises(PermissionError, match="record unavailable"):
                provider.destroy(info.sandbox_id)
        assert provider._sandbox_infos[info.sandbox_id] is info
        client.close.assert_not_called()
        assert provider.get(info.sandbox_id) is None
        assert provider.get_scoped(info.sandbox_id, thread_id="thread", user_id="alice") is None
        assert provider.destroy(info.sandbox_id) is True
        assert provider._backend.destroy.call_count == 2
        assert not provider._cleanup_retry_ids
        client.close.assert_called_once()
    finally:
        provider.reset()


def test_destroy_retry_needs_confirmed_absence_after_accepted_stop(tmp_path):
    provider, _, _ = _make_provider_with_active_sandbox(tmp_path, "terminating")
    info = provider._sandbox_infos["terminating"]
    info.container_id = "pod-uid"
    running = _observe_destroy_target(provider, info)
    provider._backend.destroy.side_effect = [RuntimeError("delete failed"), None]
    try:
        with pytest.raises(RuntimeError, match="delete failed"):
            provider.destroy(info.sandbox_id)
        with pytest.raises(RuntimeError, match="still present"):
            provider.destroy(info.sandbox_id)
        assert provider._quarantine_store().contains(info)
        running.clear()
        assert provider.destroy(info.sandbox_id) is True
        assert provider._backend.destroy.call_count == 2
        assert not provider._quarantine_store().contains(info)
    finally:
        provider.reset()


def test_destroy_keeps_reservation_while_stop_is_pending(tmp_path):
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider, _, _ = _make_provider_with_active_sandbox(tmp_path, "slow-stop")
    info = provider._sandbox_infos["slow-stop"]
    entered, finish = threading.Event(), threading.Event()
    errors = []

    def stop(_info):
        entered.set()
        assert finish.wait(5)

    def destroy():
        try:
            provider.destroy("slow-stop")
        except BaseException as exc:
            errors.append(exc)

    provider._backend.destroy.side_effect = stop
    worker = threading.Thread(target=destroy)
    worker.start()
    try:
        assert entered.wait(5)
        assert provider._sandbox_infos.get("slow-stop") is info
        assert "slow-stop" in provider._local_teardown
        assert provider._lock.acquire(blocking=False), "container I/O held the metadata lock"
        provider._lock.release()
        with pytest.raises(RuntimeError, match="teardown"):
            get_sandbox_lease_manager(provider).retain("late-holder", "slow-stop", thread_id="thread", user_id="alice")
    finally:
        finish.set()
        worker.join(5)
        provider.reset()
    assert not worker.is_alive()
    assert not errors


def test_destroy_completion_does_not_remove_a_replacement_runtime(tmp_path):
    provider, old_client, module = _make_provider_with_active_sandbox(tmp_path, "same-id")
    old_info = provider._sandbox_infos["same-id"]
    old_info.container_id = "old-generation"
    replacement = module.SandboxInfo(sandbox_id="same-id", sandbox_url="http://new", container_id="new-generation")
    new_client = MagicMock()

    def stop(info):
        assert info is old_info
        # A replacement published by a stale/external callback must survive the
        # completion of destruction of the old immutable generation.
        with provider._lock:
            provider._sandbox_infos["same-id"] = replacement
            provider._sandboxes["same-id"] = new_client

    provider._backend.destroy.side_effect = stop
    try:
        assert provider.destroy("same-id") is True
        assert provider._sandbox_infos["same-id"] is replacement
        assert provider._sandboxes["same-id"] is new_client
        old_client.close.assert_called_once()
        new_client.close.assert_not_called()
    finally:
        provider.reset()


@pytest.mark.parametrize("failed_state", ["active", "warm"])
@pytest.mark.parametrize("journal_failure", [False, True], ids=["recorded", "record-write-failed"])
def test_shutdown_retains_only_failed_resources_and_retries_them(tmp_path, monkeypatch, failed_state, journal_failure):
    provider, client, module = _make_provider_with_active_sandbox(tmp_path, "active")
    warm = module.SandboxInfo(sandbox_id="warm", sandbox_url="http://warm", container_id="warm-generation")
    provider._warm_pool["warm"] = (warm, 1.0)
    provider._warm_pool_identity["warm"] = ("alice", "thread")
    provider._stop_idle_checker = MagicMock()
    provider._stop_lease_renewal = MagicMock()
    provider._ownership.close = MagicMock()
    active = provider._sandbox_infos["active"]
    active.container_id = "active-generation"
    running = _observe_destroy_target(provider, active)
    running["warm"] = warm
    failed_id = failed_state
    failed = False
    store = provider._quarantine_store()
    mark = store.mark
    mark_calls = 0

    def record(info):
        nonlocal mark_calls
        mark_calls += 1
        if mark_calls == 1:
            assert info.sandbox_id in provider._local_teardown
            assert provider._ownership.take(info.sandbox_id) is False, "cleanup record escaped the teardown lease"
            if journal_failure:
                raise PermissionError("record storage unavailable")
        mark(info)

    monkeypatch.setattr(store, "mark", record)

    def stop(info):
        nonlocal failed
        if info.sandbox_id == failed_id and not failed:
            failed = True
            raise RuntimeError("temporary stop failure")
        running.pop(info.sandbox_id)

    provider._backend.destroy.side_effect = stop
    try:
        with pytest.raises(RuntimeError, match="shutdown"):
            provider.shutdown()
        assert provider._shutdown_called is False
        provider._ownership.close.assert_not_called()
        assert provider._cleanup_retry_ids == {failed_id}
        assert store.contains(running[failed_id]) is (not journal_failure)
        assert provider._backend.destroy.call_count == 2, "one failed resource skipped the others"
        provider.shutdown()
        assert provider._backend.destroy.call_count == 3
        assert provider._backend.destroy.call_args.args[0].sandbox_id == failed_id
        assert not provider._sandboxes and not provider._warm_pool
        provider._ownership.close.assert_called_once()
        client.close.assert_called_once()
        provider.shutdown()
        assert provider._backend.destroy.call_count == 3
    finally:
        provider.reset()


def test_shutdown_retry_still_closes_unfinished_executions(tmp_path):
    from deerflow.sandbox.lease import get_sandbox_lease_manager

    provider, _, _ = _make_provider_with_active_sandbox(tmp_path, "unfinished")
    info = provider._sandbox_infos["unfinished"]
    info.container_id = "generation-one"
    running = _observe_destroy_target(provider, info)
    manager = get_sandbox_lease_manager(provider)
    provider._active_sandbox_identity["unfinished"] = ("alice", "thread")
    provider._thread_sandboxes[("alice", "thread")] = "unfinished"
    manager.retain("unfinished-run", info.sandbox_id, thread_id="thread", user_id="alice")

    def stop(target):
        if provider._backend.destroy.call_count == 1:
            raise RuntimeError("stop failed")
        running.pop(target.sandbox_id)

    provider._backend.destroy.side_effect = stop
    try:
        with pytest.raises(RuntimeError, match="shutdown"):
            provider.shutdown()
        assert manager.binding_for("unfinished-run") == info.sandbox_id
        provider.shutdown()
        assert provider._backend.destroy.call_count == 2
        assert not running and not provider._cleanup_retry_ids
    finally:
        manager.close()
        provider.reset()


def test_shutdown_keeps_aio_warm_entries_owned_when_idle_checker_stop_times_out(tmp_path):
    """A failed reaper join must leave AIO warm entries available to a retry."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = aio_mod.threading.Lock()
    provider._shutdown_called = False
    provider._sandboxes = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    warm_info = aio_mod.SandboxInfo(sandbox_id="warm-retry", sandbox_url="http://warm-retry")
    provider._warm_pool = {"warm-retry": (warm_info, 1.0)}
    provider._warm_pool_identity = {"warm-retry": ("default", "thread-retry")}
    provider._stop_idle_checker = MagicMock(side_effect=[RuntimeError("reaper still alive"), None])
    provider._stop_lease_renewal = MagicMock()
    provider._destroy_warm_entry = MagicMock(wraps=provider._destroy_warm_entry)
    provider._backend.destroy = MagicMock()
    provider._ownership.close = MagicMock()

    with pytest.raises(RuntimeError, match="reaper still alive"):
        provider.shutdown()

    assert provider._shutdown_called is False
    assert provider._warm_pool == {"warm-retry": (warm_info, 1.0)}
    assert provider._warm_pool_identity == {"warm-retry": ("default", "thread-retry")}
    provider._destroy_warm_entry.assert_not_called()

    provider.shutdown()

    provider._destroy_warm_entry.assert_called_once_with(
        "warm-retry",
        warm_info,
        reason="shutdown",
        still_reapable=ANY,
    )
    assert provider._warm_pool == {}
    assert provider._warm_pool_identity == {}


def test_shutdown_keeps_aio_warm_entries_owned_when_lease_renewal_stop_times_out(tmp_path):
    """A live renewal worker must keep AIO ownership attached for shutdown retry."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = aio_mod.threading.Lock()
    provider._shutdown_called = False
    provider._sandboxes = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    warm_info = aio_mod.SandboxInfo(sandbox_id="warm-renewal-retry", sandbox_url="http://warm-renewal-retry")
    provider._warm_pool = {"warm-renewal-retry": (warm_info, 1.0)}
    provider._warm_pool_identity = {"warm-renewal-retry": ("default", "thread-retry")}
    provider._stop_idle_checker = MagicMock()
    provider._destroy_warm_entry = MagicMock(wraps=provider._destroy_warm_entry)
    provider._backend.destroy = MagicMock()
    provider._ownership.close = MagicMock()

    renewal_thread = MagicMock()
    renewal_thread.is_alive.side_effect = [True, True, False, False]
    provider._renewal_thread = renewal_thread

    with pytest.raises(RuntimeError, match="lease-renewal thread is still running after stop timeout"):
        provider.shutdown()

    assert provider._shutdown_called is False
    assert provider._warm_pool == {"warm-renewal-retry": (warm_info, 1.0)}
    assert provider._warm_pool_identity == {"warm-renewal-retry": ("default", "thread-retry")}
    renewal_thread.join.assert_called_once_with(timeout=5)
    provider._destroy_warm_entry.assert_not_called()
    provider._ownership.close.assert_not_called()

    provider.shutdown()

    provider._destroy_warm_entry.assert_called_once_with(
        "warm-renewal-retry",
        warm_info,
        reason="shutdown",
        still_reapable=ANY,
    )
    assert provider._warm_pool == {}
    assert provider._warm_pool_identity == {}


def test_signal_handler_forwards_original_signal_when_shutdown_fails(tmp_path, monkeypatch, caplog):
    """A fail-closed shutdown must not swallow or replace the process signal."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider.shutdown = MagicMock(side_effect=RuntimeError("renewal worker still alive"))

    forwarded = MagicMock()
    installed = {}

    def fake_getsignal(signum):
        return forwarded if signum == aio_mod.signal.SIGTERM else aio_mod.signal.SIG_IGN

    def fake_signal(signum, handler):
        installed[signum] = handler

    monkeypatch.setattr(aio_mod.signal, "getsignal", fake_getsignal)
    monkeypatch.setattr(aio_mod.signal, "signal", fake_signal)

    provider._register_signal_handlers()

    with caplog.at_level("ERROR"):
        installed[aio_mod.signal.SIGTERM](aio_mod.signal.SIGTERM, None)

    provider.shutdown.assert_called_once_with()
    forwarded.assert_called_once_with(aio_mod.signal.SIGTERM, None)
    assert "Sandbox shutdown failed while handling signal" in caplog.text


@pytest.mark.parametrize(
    ("host_owned", "expected"),
    [(False, {"SIGTERM", "SIGINT", "SIGHUP"}), (True, {"SIGHUP"})],
    ids=["standalone", "host-owned"],
)
def test_signal_handlers_leave_stop_signals_to_a_host_that_owns_shutdown(tmp_path, monkeypatch, host_owned, expected):
    """The Gateway drains runs before sandbox shutdown; only SIGHUP, which uvicorn ignores, keeps the fallback."""
    from deerflow.sandbox import sandbox_provider as registry

    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    if not hasattr(aio_mod.signal, "SIGHUP"):
        pytest.skip("SIGHUP not available on this platform")
    provider = _make_provider(tmp_path)
    provider.shutdown = MagicMock()
    forwarded = MagicMock()
    installed = {}
    monkeypatch.setattr(aio_mod.signal, "getsignal", lambda _signum: forwarded)
    monkeypatch.setattr(aio_mod.signal, "signal", lambda signum, handler: installed.__setitem__(signum, handler))

    with registry.hold_sandbox_shutdown_ownership() if host_owned else contextlib.nullcontext():
        provider._register_signal_handlers()

    assert {aio_mod.signal.Signals(signum).name for signum in installed} == expected
    installed[aio_mod.signal.SIGHUP](aio_mod.signal.SIGHUP, None)
    provider.shutdown.assert_called_once_with()
    forwarded.assert_called_once_with(aio_mod.signal.SIGHUP, None)


def test_acquire_refuses_once_shutdown_began_even_after_a_failed_teardown(tmp_path):
    """A retryable shutdown failure reopens shutdown, not admission."""
    from deerflow.sandbox.exceptions import SandboxCapacityExceededError

    provider = _make_provider(tmp_path)
    provider._lock = threading.Lock()
    provider._warm_pool = {}
    provider._shutdown_called = False
    provider._stop_idle_checker = MagicMock(side_effect=RuntimeError("reaper still alive"))
    provider._ensure_skills_projection = MagicMock()

    with pytest.raises(RuntimeError, match="reaper still alive"):
        provider.shutdown()
    assert provider._shutdown_called is False

    with pytest.raises(SandboxCapacityExceededError) as sync_exc:
        provider.acquire("thread-late", user_id="alice")
    assert sync_exc.value.reason == "shutdown"
    with pytest.raises(SandboxCapacityExceededError) as async_exc:
        asyncio.run(provider.acquire_async("thread-late", user_id="alice"))
    assert async_exc.value.reason == "shutdown"
    # A caller already queued on the per-thread serializer rechecks after its wait.
    with pytest.raises(SandboxCapacityExceededError):
        provider._acquire_internal("thread-late", user_id="alice")
    with pytest.raises(SandboxCapacityExceededError):
        asyncio.run(provider._acquire_internal_async("thread-late", user_id="alice"))
    provider._ensure_skills_projection.assert_not_called()
    provider.reset()


def test_sandbox_created_after_shutdown_began_is_rolled_back_not_tracked(tmp_path):
    """An in-flight create that finishes after shutdown's snapshot must not leak its container."""
    from deerflow.sandbox.exceptions import SandboxCapacityExceededError

    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = threading.Lock()
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._publish_ownership = MagicMock()
    provider._destroy_unready_sandbox = MagicMock()
    provider._admission_closed = True
    info = aio_mod.SandboxInfo(sandbox_id="sandbox-late", sandbox_url="http://sandbox-late")

    with pytest.raises(SandboxCapacityExceededError):
        provider._register_created_sandbox("thread-late", "sandbox-late", info, user_id="alice")

    provider._destroy_unready_sandbox.assert_called_once_with("sandbox-late", info)
    assert "sandbox-late" not in provider._sandboxes
    provider.reset()


@pytest.mark.parametrize("path", ["warm-reclaim", "discovered"])
def test_shutdown_starting_during_ownership_publish_blocks_activation(tmp_path, path):
    """Shutdown that begins during the store round trip must leave nothing active behind."""
    from deerflow.sandbox.exceptions import SandboxCapacityExceededError

    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = threading.Lock()
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._check_sandbox_reuse_policy = MagicMock()
    provider._check_tracked_sandbox_alive = MagicMock(return_value=True)
    provider._publish_ownership = MagicMock(side_effect=lambda _sandbox_id: setattr(provider, "_admission_closed", True))
    info = aio_mod.SandboxInfo(sandbox_id="sandbox-late", sandbox_url="http://sandbox-late")
    provider._warm_pool = {"sandbox-late": (info, 1.0)} if path == "warm-reclaim" else {}

    with pytest.raises(SandboxCapacityExceededError), patch.object(aio_mod, "AioSandbox") as sandbox_cls:
        if path == "warm-reclaim":
            provider._reclaim_warm_pool_sandbox("thread-late", "sandbox-late", user_id="alice")
        else:
            provider._register_discovered_sandbox("thread-late", info, user_id="alice")

    assert provider._sandboxes == {} and provider._thread_sandboxes == {}
    if path == "warm-reclaim":
        # Still warm, so shutdown's warm-pool pass destroys it.
        assert provider._warm_pool == {"sandbox-late": (info, 1.0)}
    else:
        sandbox_cls.return_value.close.assert_called_once_with()
    provider.reset()


def test_cleanup_idle_sandboxes_keeps_active_cleanup_and_delegates_warm_expiry(tmp_path):
    """AIO active-idle cleanup must remain local while warm expiry uses the shared lifecycle."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = aio_mod.threading.Lock()
    provider._sandboxes = {"active-old": MagicMock()}
    provider._sandbox_infos = {
        "active-old": aio_mod.SandboxInfo(sandbox_id="active-old", sandbox_url="http://active-old"),
    }
    provider._thread_sandboxes = {("default", "thread-old"): "active-old"}
    provider._last_activity = {"active-old": time.monotonic() - 10_000}
    provider._warm_pool = {
        "warm-old": (
            aio_mod.SandboxInfo(sandbox_id="warm-old", sandbox_url="http://warm-old"),
            0.0,
        )
    }

    calls = []
    # The idle path destroys through `_destroy_tracked`, not `destroy()`: its
    # "still idle?" re-check has to run in the same critical section that
    # reserves the teardown, so it is passed down as a predicate. Asserting on
    # `destroy` here would pass vacuously — it is no longer on this path.
    provider._destroy_tracked = MagicMock(side_effect=lambda _sandbox_id, **_kw: calls.append("active"))
    provider._reap_expired_warm = MagicMock(side_effect=lambda _idle_timeout: calls.append("warm"))

    provider._cleanup_idle_sandboxes(1.0)

    assert provider._destroy_tracked.call_count == 1
    assert provider._destroy_tracked.call_args.args == ("active-old",)
    # The gate must actually be a live predicate, not a constant-true placeholder.
    assert provider._destroy_tracked.call_args.kwargs["still_reapable"]() is True
    provider._reap_expired_warm.assert_called_once_with(1.0)
    assert calls == ["active", "warm"]


def test_create_sandbox_evicts_oldest_warm_replica_via_shared_lifecycle(tmp_path, monkeypatch):
    """Replica enforcement must destroy the oldest warm SandboxInfo before creating another."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = aio_mod.threading.Lock()
    provider._config = {"command_timeout": 600.0, "replicas": 2}
    provider._sandboxes = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}

    oldest_info = aio_mod.SandboxInfo(sandbox_id="warm-oldest", sandbox_url="http://warm-oldest")
    newest_info = aio_mod.SandboxInfo(sandbox_id="warm-newest", sandbox_url="http://warm-newest")
    created_info = aio_mod.SandboxInfo(sandbox_id="created", sandbox_url="http://created")
    provider._warm_pool = {
        "warm-newest": (newest_info, 20.0),
        "warm-oldest": (oldest_info, 10.0),
    }
    provider._backend = SimpleNamespace(
        create=MagicMock(return_value=created_info),
        destroy=MagicMock(),
    )
    monkeypatch.setattr(aio_mod.AioSandboxProvider, "_get_extra_mounts", lambda _self, _thread_id, *, user_id=None: [])
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda _url, *, timeout=60: True)

    sandbox_id = provider._create_sandbox(None, "created", user_id="default")

    assert sandbox_id == "created"
    provider._backend.destroy.assert_called_once_with(oldest_info)
    assert "warm-oldest" not in provider._warm_pool
    assert provider._warm_pool == {"warm-newest": (newest_info, 20.0)}
    assert provider._sandbox_infos["created"] is created_info


def _make_tenant_isolation_provider(tmp_path, monkeypatch):
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider = _make_provider(tmp_path)
    provider._lock = aio_mod.threading.Lock()
    provider._sandboxes = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._warm_pool = {}
    provider._active_sandbox_identity = {}
    provider._warm_pool_identity = {}
    provider._shutdown_called = False
    provider._config = {"command_timeout": 600.0, "replicas": 3, "idle_timeout": 0}

    create_calls = []

    def _create(thread_id, sandbox_id, **kwargs):
        create_calls.append((thread_id, sandbox_id, kwargs.get("user_id")))
        return aio_mod.SandboxInfo(
            sandbox_id=sandbox_id,
            sandbox_url=f"http://sandbox-{len(create_calls)}.local",
            container_name=f"deer-flow-sandbox-{sandbox_id}",
        )

    provider._backend = SimpleNamespace(
        create=MagicMock(side_effect=_create),
        destroy=MagicMock(),
        discover=MagicMock(return_value=None),
        is_alive=MagicMock(return_value=True),
        list_running=MagicMock(return_value=[]),
    )
    provider._claim_ownership = MagicMock(return_value=True)
    provider._held_teardown_lease = lambda _sandbox_id: contextlib.nullcontext()

    monkeypatch.setattr(aio_mod, "get_paths", lambda: Paths(base_dir=tmp_path))
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_get_extra_mounts",
        lambda self, thread_id, *, user_id=None: [],
    )
    monkeypatch.setattr(
        aio_mod,
        "wait_for_sandbox_ready",
        lambda _url, timeout=60: True,
    )
    return provider, create_calls, aio_mod


def test_aio_wider_id_separates_known_legacy_collision():
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    identity_a, identity_b = _LEGACY_COLLIDING_IDENTITIES
    user_a, thread_a = identity_a
    user_b, thread_b = identity_b

    old_a = hashlib.sha256(f"{user_a}:{thread_a}".encode()).hexdigest()[:8]
    old_b = hashlib.sha256(f"{user_b}:{thread_b}".encode()).hexdigest()[:8]

    assert old_a == old_b
    assert aio_mod.AioSandboxProvider._deterministic_sandbox_id(
        thread_a,
        user_a,
    ) != aio_mod.AioSandboxProvider._deterministic_sandbox_id(
        thread_b,
        user_b,
    )


def test_aio_forced_collision_never_overwrites_active_tenant(
    tmp_path,
    monkeypatch,
):
    provider, create_calls, aio_mod = _make_tenant_isolation_provider(
        tmp_path,
        monkeypatch,
    )
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_deterministic_sandbox_id",
        staticmethod(lambda thread_id, user_id: "deadbeefdeadbeef"),
    )

    sandbox_id = provider.acquire("thread-a", user_id="user-a")
    info_a = provider._sandbox_infos[sandbox_id]
    provider.release(sandbox_id)

    assert sandbox_id in provider._warm_pool

    with pytest.raises(aio_mod.SandboxIdentityCollisionError):
        provider.acquire("thread-b", user_id="user-b")

    assert provider._warm_pool[sandbox_id][0] is info_a
    provider._backend.destroy.assert_not_called()
    assert len(create_calls) == 1
    assert provider.acquire("thread-a", user_id="user-a") == sandbox_id
    assert provider._sandbox_infos[sandbox_id] is info_a


# --- #4248 regression: readiness-timeout destroy ownership ---


def _make_unready_destroy_provider(tmp_path, *, sandbox_id, base_url, monkeypatch, aio_mod):
    """Provider wired with an empty warm pool and a mock backend.

    Most callers drive ``_create_sandbox`` into the readiness-timeout branch;
    the reconcile tests use the same wiring directly. Mirrors the fixtures used
    by the warm-replica eviction test, minus the warm pool.
    """
    provider = _make_provider(tmp_path)
    provider._lock = aio_mod.threading.Lock()
    provider._config = {"command_timeout": 600.0, "replicas": 3}
    provider._warm_pool = {}
    provider._sandbox_infos = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._active_sandbox_identity = {}
    provider._warm_pool_identity = {}
    unready_info = aio_mod.SandboxInfo(sandbox_id=sandbox_id, sandbox_url=base_url)
    provider._backend = SimpleNamespace(
        create=MagicMock(return_value=unready_info),
        destroy=MagicMock(),
    )
    monkeypatch.setattr(
        aio_mod.AioSandboxProvider,
        "_get_extra_mounts",
        lambda _self, _thread_id, *, user_id=None: [],
    )
    return provider, unready_info


def test_create_sandbox_claims_ownership_before_readiness_timeout_destroy(tmp_path, monkeypatch):
    """#4248: a readiness-timeout destroy must run under a `del:` teardown lease.

    Before #4248 the unready container was reaped with a bare ``destroy`` call.
    Ownership is published by ``_register_created_sandbox`` only after the
    readiness gate, so for up to 60s the container ran unowned and a peer could
    adopt it; the subsequent stop landed on whatever turn the peer had handed it.
    """
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider, unready_info = _make_unready_destroy_provider(
        tmp_path,
        sandbox_id="unready",
        base_url="http://unready",
        monkeypatch=monkeypatch,
        aio_mod=aio_mod,
    )
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda _url, *, timeout=60: False)

    # The heartbeat releases the teardown lease on exit, so the destroy call is
    # the only place we can observe the `del:` state. Snapshot the lease at
    # the instant destroy runs.
    destroy_snapshots: list = []

    def destroy_spy(info):
        destroy_snapshots.append(provider._ownership._leases.get(info.sandbox_id))

    provider._backend.destroy.side_effect = destroy_spy

    with pytest.raises(RuntimeError, match="failed to become ready"):
        provider._create_sandbox("thread-4248", "unready", user_id="user-4248")

    provider._backend.destroy.assert_called_once_with(unready_info)
    assert destroy_snapshots, "destroy must run inside the held teardown lease"
    lease = destroy_snapshots[0]
    assert lease is not None, "teardown lease must be held while destroy runs"
    assert lease.owner_id == provider._owner_id
    assert lease.destroying is True, "destroy must run under a `del:` teardown lease"


@pytest.mark.anyio
async def test_create_sandbox_async_claims_ownership_before_readiness_timeout_destroy(tmp_path, monkeypatch):
    """#4248 (async path): same teardown-lease guard on the async readiness branch."""
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider, unready_info = _make_unready_destroy_provider(
        tmp_path,
        sandbox_id="unready-async",
        base_url="http://unready-async",
        monkeypatch=monkeypatch,
        aio_mod=aio_mod,
    )

    async def fake_wait_async(_url, *, timeout=60, poll_interval=1.0):
        return False

    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready_async", fake_wait_async)
    monkeypatch.setattr(
        aio_mod,
        "wait_for_sandbox_ready",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("sync readiness should not be used")),
    )

    destroy_snapshots: list = []

    def destroy_spy(info):
        destroy_snapshots.append(provider._ownership._leases.get(info.sandbox_id))

    provider._backend.destroy.side_effect = destroy_spy

    with pytest.raises(RuntimeError, match="failed to become ready"):
        await provider._create_sandbox_async("thread-4248-async", "unready-async", user_id="user-4248-async")

    provider._backend.destroy.assert_called_once_with(unready_info)
    assert destroy_snapshots, "destroy must run inside the held teardown lease"
    lease = destroy_snapshots[0]
    assert lease is not None
    assert lease.owner_id == provider._owner_id
    assert lease.destroying is True, "destroy must run under a `del:` teardown lease"


def test_create_sandbox_skips_destroy_when_unready_sandbox_owned_by_peer(tmp_path, monkeypatch):
    """#4248 fail-closed: if a peer already owns the unready container, do not stop it.

    The lease refuses our teardown claim, so the container is left for the peer
    to reap via its own reconciliation. Stopping it anyway would be the
    cross-instance kill this guard exists to prevent.
    """
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider, unready_info = _make_unready_destroy_provider(
        tmp_path,
        sandbox_id="peer-owned",
        base_url="http://peer-owned",
        monkeypatch=monkeypatch,
        aio_mod=aio_mod,
    )
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda _url, *, timeout=60: False)

    # Every claim refuses: peer holds the lease (or the store cannot answer).
    provider._ownership.claim = lambda _sid, *, for_destroy=False: False

    with pytest.raises(RuntimeError, match="failed to become ready"):
        provider._create_sandbox("thread-peer", "peer-owned", user_id="user-peer")

    provider._backend.destroy.assert_not_called()


def test_reconcile_does_not_adopt_a_container_whose_unready_teardown_is_reserved(tmp_path, monkeypatch):
    """#4248 follow-up: the readiness-timeout destroy must hold the local
    reservation, not just the cross-instance claim.

    The claim succeeds against our own lease by design, so without
    ``_reserve_local_teardown`` there is a window — readiness failed, claim not
    yet written — in which the idle checker's ``_reconcile_orphans`` sees the
    container running, untracked, and past its recovery grace, and adopts it
    into ``_warm_pool``. The claim then still succeeds (the lease is ours) and
    the stop lands on an entry this instance has just adopted, leaving a dead
    warm entry for the next reclaim to hand out. This is the same interleaving
    shape as ``test_reconcile_does_not_adopt_a_container_this_instance_is_tearing_down``
    in ``test_sandbox_orphan_reconciliation.py``.
    """
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider, unready_info = _make_unready_destroy_provider(
        tmp_path,
        sandbox_id="unready-race",
        base_url="http://unready-race",
        monkeypatch=monkeypatch,
        aio_mod=aio_mod,
    )
    provider._unowned_since = {}
    provider._backend.list_running = MagicMock(return_value=[unready_info])
    monkeypatch.setattr(aio_mod, "wait_for_sandbox_ready", lambda _url, *, timeout=60: False)

    # Park the destroy thread after it has reserved the local teardown but
    # before the `del:` claim lands — the exact window reconcile would adopt in.
    at_claim, let_claim = threading.Event(), threading.Event()
    real_claim = provider._claim_ownership

    def gated_claim(sandbox_id, *, for_destroy=False):
        if for_destroy:
            at_claim.set()
            assert let_claim.wait(timeout=5)
        return real_claim(sandbox_id, for_destroy=for_destroy)

    provider._claim_ownership = gated_claim
    reaper = threading.Thread(
        target=lambda: provider._destroy_unready_sandbox("unready-race", unready_info),
        daemon=True,
    )
    reaper.start()
    try:
        assert at_claim.wait(timeout=5), "the unready destroy never reached its claim"
        # Reserved locally, still running, untracked, and the `del:` marker is
        # not written yet — exactly the shape reconcile would have adopted
        # before the reservation wrapped this path.
        provider._reconcile_orphans()
        assert "unready-race" not in provider._warm_pool, "reconcile adopted a container this instance is tearing down"
    finally:
        let_claim.set()
        reaper.join(timeout=5)

    # The reservation is released once the stop returns, and the destroy did run.
    provider._backend.destroy.assert_called_once_with(unready_info)
    assert provider._local_teardown == set(), "a teardown reservation outlived the stop it guarded"


def test_reconcile_adopts_unready_container_when_no_teardown_is_in_flight(tmp_path, monkeypatch):
    """Mirror of the interleaving test: with no destroy running, the same
    not-yet-registered container *is* adoptable, so the guard above cannot
    over-block legitimate reconciliation of a container whose creator crashed
    before the readiness gate.
    """
    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    provider, unready_info = _make_unready_destroy_provider(
        tmp_path,
        sandbox_id="adoptable",
        base_url="http://adoptable",
        monkeypatch=monkeypatch,
        aio_mod=aio_mod,
    )
    provider._unowned_since = {}
    provider._backend.list_running = MagicMock(return_value=[unready_info])

    provider._reconcile_orphans()

    assert "adoptable" in provider._warm_pool, "reconcile must still adopt a genuinely unowned container"


def test_deterministic_sandbox_id_matches_shared_identity():
    from deerflow.sandbox.identity import derive_sandbox_scope_token

    aio_mod = importlib.import_module("deerflow.community.aio_sandbox.aio_sandbox_provider")
    assert aio_mod.AioSandboxProvider._deterministic_sandbox_id("t-1", "u-1") == derive_sandbox_scope_token(user_id="u-1", thread_id="t-1")


def test_aio_sandbox_file_operation_lock_key_canonicalizes_symlink_aliases(tmp_path):
    """Symlink aliases inside local AIO mounts resolve to their target's lock key."""
    from deerflow.community.aio_sandbox.aio_sandbox import AioSandbox
    from deerflow.sandbox.file_operation_lock import get_file_operation_lock

    work_dir = tmp_path / "user-data" / "workspace"
    uploads_dir = tmp_path / "user-data" / "uploads"
    custom_dir = tmp_path / "shared-custom"
    work_dir.mkdir(parents=True)
    uploads_dir.mkdir(parents=True)
    custom_dir.mkdir(parents=True)

    target_upload = uploads_dir / "doc.txt"
    target_upload.write_text("hello")
    target_custom = custom_dir / "team.txt"
    target_custom.write_text("shared")

    # Container-absolute symlink, relative symlink, custom-mount symlink, escape symlink, and cycle.
    (work_dir / "abs-alias.txt").symlink_to("/mnt/user-data/uploads/doc.txt")
    (work_dir / "rel-alias.txt").symlink_to("../uploads/doc.txt")
    (work_dir / "uploads-dir").symlink_to("/mnt/user-data/uploads")
    (work_dir / "custom-alias.txt").symlink_to("/shared/team.txt")
    (work_dir / "escape-alias.txt").symlink_to("/tmp/private.txt")
    (work_dir / "loop-a").symlink_to("loop-b")
    (work_dir / "loop-b").symlink_to("loop-a")

    shared_mounts = (("/shared", str(custom_dir.resolve())),)
    local_mounts = (
        ("/shared", str(custom_dir.resolve())),
        ("/mnt/user-data/workspace", str(work_dir.resolve())),
        ("/mnt/user-data/uploads", str(uploads_dir.resolve())),
    )

    lead = AioSandbox(id="sb-lead", base_url="http://localhost:8080")
    sub = AioSandbox(id="sb-sub", base_url="http://localhost:8081")
    for sb in (lead, sub):
        sb.set_shared_data_scope("thread:2:u1:t1", shared_mounts=shared_mounts, local_mounts=local_mounts)

    direct_key = lead.file_operation_lock_key("/mnt/user-data/uploads/doc.txt")
    assert lead.file_operation_lock_key("/mnt/user-data/workspace/abs-alias.txt") == direct_key
    assert sub.file_operation_lock_key("/mnt/user-data/workspace/rel-alias.txt") == direct_key
    assert sub.file_operation_lock_key("/mnt/user-data/workspace/uploads-dir/doc.txt") == direct_key
    assert get_file_operation_lock(lead, "/mnt/user-data/workspace/abs-alias.txt") is get_file_operation_lock(sub, "/mnt/user-data/uploads/doc.txt")

    # Symlink into a custom writable mount selects the shared aio-mount lock key.
    assert lead.file_operation_lock_key("/mnt/user-data/workspace/custom-alias.txt") == sub.file_operation_lock_key("/shared/team.txt")
    assert lead.file_operation_lock_key("/mnt/user-data/workspace/custom-alias.txt")[0] == "aio-mount"

    # Symlink to a container-private path isolates the lock to each sandbox.
    assert lead.file_operation_lock_key("/mnt/user-data/workspace/escape-alias.txt") == ("sb-lead", "/tmp/private.txt")
    assert sub.file_operation_lock_key("/mnt/user-data/workspace/escape-alias.txt") == ("sb-sub", "/tmp/private.txt")

    # Symlink loops terminate gracefully and fall back to the normalized virtual path.
    assert lead.file_operation_lock_key("/mnt/user-data/workspace/loop-a") == ("thread:2:u1:t1", "/mnt/user-data/workspace/loop-a")


def test_aio_sandbox_unifies_builtin_thread_mount_and_configured_local_bind_lock_keys(tmp_path, monkeypatch):
    """Local AIO built-in thread mounts and configured binds to the same host dir share one lock; remote keeps thread fallback."""
    from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend
    from deerflow.community.aio_sandbox.sandbox_info import SandboxInfo
    from deerflow.sandbox.file_operation_lock import get_file_operation_lock

    thread_id = "thread-unified"
    user_id = "alice"
    provider = _make_provider(tmp_path)
    provider._config["thread_data_mounts"] = True
    workspace_host_dir = next(host_dir for host_dir, container_path, _ro in provider._get_thread_mounts(thread_id, user_id=user_id) if container_path == "/mnt/user-data/workspace")
    provider._config["mounts"] = [
        SimpleNamespace(host_path=workspace_host_dir, container_path="/mnt/project", read_only=False),
    ]
    provider._lock = threading.Lock()
    provider._sandbox_infos = {}
    provider._warm_pool = {}
    provider._thread_sandboxes = {}
    provider._last_activity = {}
    provider._acquire_inflight = {}
    monkeypatch.setattr(provider, "_check_sandbox_reuse_policy", lambda info, uid: None)
    monkeypatch.setattr(provider, "_publish_ownership", lambda sandbox_id: 1)

    sb_a_id = provider._register_created_sandbox(
        thread_id,
        "aio-local-a",
        SandboxInfo(sandbox_id="aio-local-a", sandbox_url="http://127.0.0.1:8101"),
        user_id=user_id,
    )
    sb_b_id = provider._register_created_sandbox(
        SkillSandboxScope(thread_id, {"specialist"}),
        "aio-local-b",
        SandboxInfo(sandbox_id="aio-local-b", sandbox_url="http://127.0.0.1:8102"),
        user_id=user_id,
    )
    sb_a = provider.get(sb_a_id)
    sb_b = provider.get(sb_b_id)
    assert sb_a is not None and sb_b is not None

    ws_key = sb_a.file_operation_lock_key("/mnt/user-data/workspace/a.txt")
    bind_key = sb_b.file_operation_lock_key("/mnt/project/a.txt")
    assert ws_key[0] == "aio-mount"
    assert ws_key == bind_key
    ws_lock = get_file_operation_lock(sb_a, "/mnt/user-data/workspace/a.txt")
    bind_lock = get_file_operation_lock(sb_b, "/mnt/project/a.txt")
    assert ws_lock is bind_lock
    with ws_lock:
        assert not bind_lock.acquire(blocking=False)

    # Remote backends cannot see host paths and keep the thread-scoped fallback.
    remote_provider = _make_provider(tmp_path)
    remote_provider._config["thread_data_mounts"] = None
    remote_provider._config["mounts"] = provider._config["mounts"]
    remote_provider._backend = RemoteSandboxBackend.__new__(RemoteSandboxBackend)
    remote_provider._lock = threading.Lock()
    remote_provider._sandbox_infos = {}
    remote_provider._warm_pool = {}
    remote_provider._thread_sandboxes = {}
    remote_provider._last_activity = {}
    remote_provider._acquire_inflight = {}
    monkeypatch.setattr(remote_provider, "_check_sandbox_reuse_policy", lambda info, uid: None)
    monkeypatch.setattr(remote_provider, "_publish_ownership", lambda sandbox_id: 1)

    remote_id = remote_provider._register_created_sandbox(
        thread_id,
        "aio-remote-u",
        SandboxInfo(sandbox_id="aio-remote-u", sandbox_url="http://127.0.0.1:8103"),
        user_id=user_id,
    )
    remote_sb = remote_provider.get(remote_id)
    assert remote_sb is not None
    assert remote_sb.file_operation_lock_key("/mnt/user-data/workspace/a.txt")[0].startswith("thread:")
