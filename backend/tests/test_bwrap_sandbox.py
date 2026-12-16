from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from deerflow.config.sandbox_config import BwrapCgroupConfig, BwrapSandboxConfig
from deerflow.sandbox.bwrap import BwrapSandbox, BwrapSandboxProvider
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
    assert args[-4:] == ["--", "/bin/sh", "-c", "echo hi"]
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
    )

    sandbox.execute_command("echo hi")

    args = captured["args"]
    assert args[:4] == [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--quiet",
    ]
    assert "MemoryMax=2G" in args
    assert "TasksMax=128" in args
    assert "CPUQuota=200%" in args
    assert args[args.index("--") + 1] == "/usr/bin/bwrap"


def test_bwrap_cgroup_requires_systemd_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    sandbox = BwrapSandbox(
        "bwrap:user:thread",
        path_mappings=_workspace_mapping(tmp_path),
        bwrap_config=BwrapSandboxConfig(cgroup=BwrapCgroupConfig(memory_max="2G")),
        bwrap_path="/usr/bin/bwrap",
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


def test_bwrap_cgroup_config_rejects_invalid_values() -> None:
    with pytest.raises(ValueError):
        BwrapCgroupConfig(cpu_max="not-a-limit")
    with pytest.raises(ValueError):
        BwrapCgroupConfig(pids_max=0)


def test_provider_acquires_bwrap_sandbox(monkeypatch) -> None:
    monkeypatch.setattr(BwrapSandboxProvider, "_require_runtime", staticmethod(lambda: "/usr/bin/bwrap"))
    monkeypatch.setattr(BwrapSandboxProvider, "_setup_path_mappings", lambda self: [])
    monkeypatch.setattr(BwrapSandboxProvider, "_load_sandbox_environment", lambda self: {})
    monkeypatch.setattr(BwrapSandboxProvider, "_ensure_skills_projection", staticmethod(lambda *args, **kwargs: None))

    provider = BwrapSandboxProvider()
    assert provider.acquire() == "bwrap"
    assert isinstance(provider.get("bwrap"), BwrapSandbox)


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
