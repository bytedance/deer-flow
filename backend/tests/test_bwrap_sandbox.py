from __future__ import annotations

import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from deerflow.config.sandbox_config import BwrapCgroupConfig, BwrapSandboxConfig
from deerflow.sandbox.bwrap import BwrapSandbox, BwrapSandboxProvider
from deerflow.sandbox.command_scope import CommandScopeCancelled, command_owner
from deerflow.sandbox.exceptions import SandboxRuntimeError
from deerflow.sandbox.local.local_sandbox import LocalSandbox, PathMapping


def _capture_exec(monkeypatch):
    captured: dict[str, object] = {}

    def fake_run(args, timeout, env=None):
        captured["args"] = args
        captured["timeout"] = timeout
        captured["env"] = env
        return "ok", "", 0, False

    monkeypatch.setattr(LocalSandbox, "_run_posix_command", staticmethod(fake_run))
    return captured


def _workspace_mapping(tmp_path: Path) -> list[PathMapping]:
    workspace = tmp_path / "workspace"
    skills = tmp_path / "skills"
    workspace.mkdir()
    skills.mkdir()
    return [
        PathMapping(
            container_path="/mnt/user-data/workspace",
            local_path=str(workspace),
            read_only=False,
        ),
        PathMapping(
            container_path="/mnt/skills",
            local_path=str(skills),
            read_only=True,
        ),
    ]


def test_provider_requires_linux(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")

    with pytest.raises(SandboxRuntimeError, match="Linux-only"):
        BwrapSandboxProvider._require_runtime()


def test_provider_requires_bwrap(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: None)

    with pytest.raises(SandboxRuntimeError, match="bubblewrap"):
        BwrapSandboxProvider._require_runtime()


def test_provider_uses_bwrap_ids() -> None:
    assert BwrapSandboxProvider._sandbox_id_for_thread("thread-1", "user-1") == "bwrap:user-1:thread-1"
    assert BwrapSandboxProvider._key_from_sandbox_id("bwrap:user-1:thread-1") == ("user-1", "thread-1")


def test_bwrap_command_binds_mapped_paths_and_isolates_network(tmp_path, monkeypatch) -> None:
    captured = _capture_exec(monkeypatch)
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_path="/usr/bin/bwrap",
    )

    result = sandbox.execute_command("echo hi")

    assert result == "ok"
    assert result.exit_code == 0
    args = captured["args"]
    assert args[0] == "/usr/bin/bwrap"
    assert "--unshare-all" in args
    assert "--share-net" not in args
    assert "--die-with-parent" in args
    assert "--new-session" in args
    assert "--cap-drop" in args and "ALL" in args
    assert "--bind" in args
    assert args[args.index("--bind") + 1 : args.index("--bind") + 3] == [
        str(tmp_path / "workspace"),
        "/mnt/user-data/workspace",
    ]
    assert "--ro-bind" in args
    assert any(args[index : index + 3] == ["--ro-bind", str(tmp_path / "skills"), "/mnt/skills"] for index in range(len(args) - 2))
    assert "--chdir" in args
    assert args[args.index("--chdir") + 1] == "/mnt/user-data/workspace"
    assert args[-4:] == ["--", sandbox._bash_path, "-c", "echo hi"]
    assert "/etc" not in args
    assert "/etc/shadow" not in args
    assert "/etc/resolv.conf" in args
    assert captured["env"]["HOME"] == "/mnt/user-data/workspace"
    assert captured["env"]["TMPDIR"] == "/tmp"


def test_bwrap_share_network_is_opt_in(tmp_path, monkeypatch) -> None:
    captured = _capture_exec(monkeypatch)
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_config=BwrapSandboxConfig(share_network=True),
        bwrap_path="/usr/bin/bwrap",
    )

    sandbox.execute_command("echo hi")

    assert "--share-net" in captured["args"]


def test_bwrap_cgroup_limits_use_systemd_run(tmp_path, monkeypatch) -> None:
    captured = _capture_exec(monkeypatch)
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_config=BwrapSandboxConfig(
            cgroup=BwrapCgroupConfig(
                memory_max="2G",
                pids_max=128,
                cpu_max="200000 100000",
            )
        ),
        bwrap_path="/usr/bin/bwrap",
        systemd_run_path="/usr/bin/systemd-run",
        validate_cgroup=False,
    )

    sandbox.execute_command("echo hi")

    args = captured["args"]
    assert args[:5] == [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
    ]
    assert "MemoryMax=2G" in args
    assert "TasksMax=128" in args
    assert "CPUQuota=200%" in args
    assert "CPUQuotaPeriodSec=100ms" in args
    assert args[args.index("--") + 1] == "/usr/bin/bwrap"


def test_bwrap_cgroup_requires_systemd_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_config=BwrapSandboxConfig(cgroup=BwrapCgroupConfig(memory_max="2G")),
        bwrap_path="/usr/bin/bwrap",
        validate_cgroup=False,
    )

    with pytest.raises(SandboxRuntimeError, match="systemd-run"):
        sandbox.execute_command("echo hi")


def test_bwrap_file_operations_delegate_to_local_sandbox(tmp_path) -> None:
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_path="/usr/bin/bwrap",
    )

    sandbox.write_file("/mnt/user-data/workspace/hello.txt", "hello")
    assert sandbox.read_file("/mnt/user-data/workspace/hello.txt") == "hello"
    assert sandbox.download_file("/mnt/user-data/workspace/hello.txt") == b"hello"
    assert sandbox.list_dir("/mnt/user-data/workspace") == ["/mnt/user-data/workspace/hello.txt"]


def test_bwrap_file_tools_reject_unmapped_paths(tmp_path) -> None:
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_path="/usr/bin/bwrap",
    )

    with pytest.raises(PermissionError):
        sandbox.read_file("/etc/passwd")
    with pytest.raises(PermissionError):
        sandbox.write_file("/tmp/evil", "x")
    with pytest.raises(PermissionError):
        sandbox.list_dir("/etc")
    with pytest.raises(PermissionError):
        sandbox.glob("/etc", "**/*")
    with pytest.raises(PermissionError):
        sandbox.grep("/etc", "root")


def test_bwrap_file_tools_enforce_readonly_and_acp(tmp_path) -> None:
    acp = tmp_path / "acp"
    acp.mkdir()
    mappings = _workspace_mapping(tmp_path) + [
        PathMapping(
            container_path="/mnt/acp-workspace",
            local_path=str(acp),
            read_only=False,
        )
    ]
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=mappings,
        bwrap_path="/usr/bin/bwrap",
    )

    with pytest.raises(PermissionError):
        sandbox.write_file("/mnt/skills/x.txt", "x")
    with pytest.raises(PermissionError):
        sandbox.write_file("/mnt/acp-workspace/x.txt", "x")
    with pytest.raises(PermissionError):
        sandbox.update_file("/mnt/acp-workspace/x.txt", b"x")
    (acp / "ok.txt").write_text("ok", encoding="utf-8")
    assert sandbox.read_file("/mnt/acp-workspace/ok.txt") == "ok"


def test_bwrap_virtual_parent_listing_does_not_read_host_directory(tmp_path, monkeypatch) -> None:
    child = tmp_path / "child"
    child.mkdir()
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=[
            PathMapping(
                container_path="/virtual-parent/child",
                local_path=str(child),
                read_only=False,
            )
        ],
        bwrap_path="/usr/bin/bwrap",
    )

    def _must_not_list(*args, **kwargs):
        raise AssertionError("virtual parent listing must not fall back to host I/O")

    monkeypatch.setattr(sandbox._delegate, "list_dir", _must_not_list)
    assert sandbox.list_dir("/virtual-parent") == ["/virtual-parent/child/"]


def test_bwrap_preserves_virtual_paths_in_written_content(tmp_path) -> None:
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_path="/usr/bin/bwrap",
    )

    sandbox.write_file(
        "/mnt/user-data/workspace/run.sh",
        "cd /mnt/user-data/workspace\n",
    )

    assert (tmp_path / "workspace" / "run.sh").read_text(encoding="utf-8") == "cd /mnt/user-data/workspace\n"
    assert sandbox.read_file("/mnt/user-data/workspace/run.sh") == "cd /mnt/user-data/workspace\n"


def test_bwrap_marks_read_failures_for_error_prefixed_content(tmp_path) -> None:
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_path="/usr/bin/bwrap",
    )
    sandbox.write_file("/mnt/user-data/workspace/error.txt", "Error: old\n")

    assert sandbox.marks_read_failures is True
    assert sandbox.read_file("/mnt/user-data/workspace/error.txt") == "Error: old\n"


def test_bwrap_missing_writable_bind_fails_closed(tmp_path) -> None:
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=[
            PathMapping(
                container_path="/mnt/user-data/workspace",
                local_path=str(tmp_path / "missing"),
                read_only=False,
            )
        ],
        bwrap_path="/usr/bin/bwrap",
    )

    with pytest.raises(SandboxRuntimeError, match="bind source is missing") as exc_info:
        sandbox.execute_command("echo hi")

    assert "/mnt/user-data/workspace" in str(exc_info.value)
    assert str(tmp_path / "missing") not in str(exc_info.value)


def test_bwrap_cgroup_preserves_cpu_period(tmp_path, monkeypatch) -> None:
    captured = _capture_exec(monkeypatch)
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_config=BwrapSandboxConfig(cgroup=BwrapCgroupConfig(cpu_max="10000 20000")),
        bwrap_path="/usr/bin/bwrap",
        systemd_run_path="/usr/bin/systemd-run",
        validate_cgroup=False,
    )

    sandbox.execute_command("echo hi")

    assert "CPUQuota=50%" in captured["args"]
    assert "CPUQuotaPeriodSec=20ms" in captured["args"]


def test_bwrap_cgroup_max_only_skips_systemd_run(tmp_path, monkeypatch) -> None:
    captured = _capture_exec(monkeypatch)
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_config=BwrapSandboxConfig(cgroup=BwrapCgroupConfig(cpu_max="max")),
        bwrap_path="/usr/bin/bwrap",
        systemd_run_path="/usr/bin/systemd-run",
        validate_cgroup=False,
    )

    sandbox.execute_command("echo hi")

    assert captured["args"][0] == "/usr/bin/bwrap"


def test_bwrap_cgroup_serializes_concurrent_commands(tmp_path, monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()
    second_attempt = threading.Event()
    active = 0
    max_active = 0
    active_lock = threading.Lock()

    def fake_run(args, timeout, env=None):
        nonlocal active, max_active
        with active_lock:
            active += 1
            max_active = max(max_active, active)
        started.set()
        assert release.wait(5)
        with active_lock:
            active -= 1
        return "ok", "", 0, False

    monkeypatch.setattr(LocalSandbox, "_run_posix_command", staticmethod(fake_run))
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_config=BwrapSandboxConfig(cgroup=BwrapCgroupConfig(memory_max="2G")),
        bwrap_path="/usr/bin/bwrap",
        systemd_run_path="/usr/bin/systemd-run",
        validate_cgroup=False,
    )

    original_acquire = sandbox._cgroup_lock.acquire
    attempts = 0

    def tracked_acquire(timeout=-1):
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            second_attempt.set()
        return original_acquire(timeout)

    sandbox._cgroup_lock.acquire = tracked_acquire

    def execute(owner: str) -> None:
        with command_owner(sandbox, owner):
            sandbox.execute_command(f"echo {owner}")

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(execute, "first")
        assert started.wait(5)
        second = executor.submit(execute, "second")
        assert second_attempt.wait(5)
        assert not second.done()
        assert active == 1
        release.set()
        first.result(timeout=5)
        second.result(timeout=5)

    assert max_active == 1


def test_cancelled_bwrap_waiter_does_not_start_after_active_command(tmp_path, monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()
    second_attempt = threading.Event()
    calls: list[str] = []
    calls_lock = threading.Lock()

    def fake_run(args, timeout, env=None):
        with calls_lock:
            calls.append(args[-1])
        started.set()
        assert release.wait(5)
        return "ok", "", 0, False

    monkeypatch.setattr(LocalSandbox, "_run_posix_command", staticmethod(fake_run))
    sandbox = BwrapSandbox(
        "bwrap:user:cancelled-waiter",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_config=BwrapSandboxConfig(cgroup=BwrapCgroupConfig(memory_max="2G")),
        bwrap_path="/usr/bin/bwrap",
        systemd_run_path="/usr/bin/systemd-run",
        validate_cgroup=False,
    )

    original_acquire = sandbox._cgroup_lock.acquire
    attempts = 0

    def tracked_acquire(timeout=-1):
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            second_attempt.set()
        return original_acquire(timeout)

    sandbox._cgroup_lock.acquire = tracked_acquire

    def execute(owner: str) -> None:
        with command_owner(sandbox, owner):
            sandbox.execute_command(f"echo {owner}")

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(execute, "active")
        assert started.wait(5)
        waiter = executor.submit(execute, "queued")
        assert second_attempt.wait(5)
        sandbox.request_command_cancel("queued")
        with pytest.raises(CommandScopeCancelled):
            waiter.result(timeout=1)
        assert not release.is_set()
        assert calls == ["echo active"]
        release.set()
        first.result(timeout=5)

    assert calls == ["echo active"]


def test_bwrap_cgroup_lock_survives_sandbox_cache_replacement(tmp_path, monkeypatch) -> None:
    started = threading.Event()
    release = threading.Event()
    second_attempt = threading.Event()
    active = 0
    max_active = 0
    active_lock = threading.Lock()

    def fake_run(args, timeout, env=None):
        nonlocal active, max_active
        with active_lock:
            active += 1
            max_active = max(max_active, active)
        started.set()
        assert release.wait(5)
        with active_lock:
            active -= 1
        return "ok", "", 0, False

    monkeypatch.setattr(LocalSandbox, "_run_posix_command", staticmethod(fake_run))
    mappings = _workspace_mapping(tmp_path)
    config = BwrapSandboxConfig(cgroup=BwrapCgroupConfig(memory_max="2G"))
    old_client = BwrapSandbox(
        "bwrap:user:replacement",
        path_mappings=mappings,
        bwrap_config=config,
        bwrap_path="/usr/bin/bwrap",
        systemd_run_path="/usr/bin/systemd-run",
        validate_cgroup=False,
    )
    replacement = BwrapSandbox(
        "bwrap:user:replacement",
        path_mappings=mappings,
        bwrap_config=config,
        bwrap_path="/usr/bin/bwrap",
        systemd_run_path="/usr/bin/systemd-run",
        validate_cgroup=False,
    )
    assert old_client._cgroup_lock is replacement._cgroup_lock

    original_acquire = old_client._cgroup_lock.acquire
    attempts = 0

    def tracked_acquire(timeout=-1):
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            second_attempt.set()
        return original_acquire(timeout)

    old_client._cgroup_lock.acquire = tracked_acquire

    def execute(sandbox: BwrapSandbox, owner: str) -> None:
        with command_owner(sandbox, owner):
            sandbox.execute_command(f"echo {owner}")

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(execute, old_client, "old")
        assert started.wait(5)
        second = executor.submit(execute, replacement, "replacement")
        assert second_attempt.wait(5)
        assert not second.done()
        assert active == 1
        release.set()
        first.result(timeout=5)
        second.result(timeout=5)

    assert max_active == 1


def test_provider_creation_does_not_block_cached_lookup(monkeypatch) -> None:
    monkeypatch.setattr(BwrapSandboxProvider, "_require_runtime", staticmethod(lambda: "/usr/bin/bwrap"))
    monkeypatch.setattr(BwrapSandboxProvider, "_setup_path_mappings", lambda self: [])
    monkeypatch.setattr(BwrapSandboxProvider, "_load_sandbox_environment", lambda self: {})
    monkeypatch.setattr(BwrapSandboxProvider, "_ensure_skills_projection", staticmethod(lambda *args, **kwargs: None))
    monkeypatch.setattr(BwrapSandboxProvider, "_load_bwrap_config", lambda self: BwrapSandboxConfig())
    monkeypatch.setattr(BwrapSandboxProvider, "_build_thread_path_mappings", staticmethod(lambda *args, **kwargs: []))

    started = threading.Event()
    release = threading.Event()

    def fake_create(sandbox_id, path_mappings):
        started.set()
        assert release.wait(5)
        return SimpleNamespace(id=sandbox_id, path_mappings=path_mappings, _agent_written_paths={})

    monkeypatch.setattr(BwrapSandboxProvider, "_create_sandbox", lambda self, sandbox_id, path_mappings: fake_create(sandbox_id, path_mappings))
    provider = BwrapSandboxProvider()
    cached = SimpleNamespace(id="bwrap:user:cached", path_mappings=[])
    provider._thread_sandboxes[("user", "cached")] = cached

    with ThreadPoolExecutor(max_workers=2) as executor:
        creating = executor.submit(provider.acquire, "slow", user_id="user")
        assert started.wait(5)
        lookup = executor.submit(provider.get, "bwrap:user:cached")
        try:
            assert lookup.result(timeout=1) is cached
        finally:
            release.set()
        assert creating.result(timeout=5) == "bwrap:user:slow"


def test_bwrap_cgroup_validation_fails_closed(monkeypatch) -> None:
    import deerflow.sandbox.bwrap.bwrap_sandbox as module

    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stderr="not delegated"),
    )

    with pytest.raises(SandboxRuntimeError, match="cgroup validation failed"):
        BwrapSandbox(
            "bwrap:test",
            bwrap_config=BwrapSandboxConfig(cgroup=BwrapCgroupConfig(memory_max="2G")),
            bwrap_path="/usr/bin/bwrap",
            systemd_run_path="/usr/bin/systemd-run",
        )


def test_bwrap_timeout_notice_describes_process_lifetime() -> None:
    assert "PID namespace" in BwrapSandbox._timeout_notice(10)


def test_bwrap_cgroup_config_rejects_invalid_values() -> None:
    with pytest.raises(ValueError):
        BwrapCgroupConfig(cpu_max="not-a-limit")
    with pytest.raises(ValueError):
        BwrapCgroupConfig(pids_max=0)
    with pytest.raises(ValueError):
        BwrapCgroupConfig(cpu_max="10000 500")
    with pytest.raises(ValueError):
        BwrapCgroupConfig(cpu_max="10000 2000000")


def test_provider_acquires_bwrap_sandbox(monkeypatch) -> None:
    monkeypatch.setattr(BwrapSandboxProvider, "_require_runtime", staticmethod(lambda: "/usr/bin/bwrap"))
    monkeypatch.setattr(BwrapSandboxProvider, "_setup_path_mappings", lambda self: [])
    monkeypatch.setattr(BwrapSandboxProvider, "_load_sandbox_environment", lambda self: {})
    monkeypatch.setattr(BwrapSandboxProvider, "_ensure_skills_projection", staticmethod(lambda *args, **kwargs: None))
    monkeypatch.setattr(BwrapSandboxProvider, "_load_bwrap_config", lambda self: BwrapSandboxConfig())

    provider = BwrapSandboxProvider()
    assert provider.acquire() == "bwrap"
    assert isinstance(provider.get("bwrap"), BwrapSandbox)


def test_provider_propagates_bwrap_config_read_error(monkeypatch) -> None:
    import deerflow.sandbox.bwrap.bwrap_sandbox_provider as module

    monkeypatch.setattr(
        module,
        "get_app_config",
        lambda: (_ for _ in ()).throw(RuntimeError("config unreadable")),
    )
    monkeypatch.setattr(BwrapSandboxProvider, "_setup_path_mappings", lambda self: [])
    monkeypatch.setattr(BwrapSandboxProvider, "_load_sandbox_environment", lambda self: {})

    with pytest.raises(SandboxRuntimeError, match="Failed to load sandbox.options configuration"):
        BwrapSandboxProvider()


@pytest.mark.skipif(sys.platform != "linux" or shutil.which("bwrap") is None, reason="bwrap requires Linux and the bubblewrap binary")
def test_bwrap_executes_a_real_command(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sandbox = BwrapSandbox(
        "bwrap:test",
        path_mappings=[
            PathMapping(
                container_path="/mnt/user-data/workspace",
                local_path=str(workspace),
            )
        ],
        bwrap_path=shutil.which("bwrap"),
    )

    result = sandbox.execute_command("echo hello > /mnt/user-data/workspace/out.txt && cat /mnt/user-data/workspace/out.txt")

    assert "hello" in result
    assert (workspace / "out.txt").read_text() == "hello\n"
