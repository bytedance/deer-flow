"""Issue #2873 regression — the public Sandbox API must honor the documented
/mnt/user-data contract uniformly across implementations.

Today AIO sandbox already accepts /mnt/user-data/... paths directly because the
container has those paths bind-mounted per-thread. LocalSandbox, however,
externalises that translation to ``deerflow.sandbox.tools`` via ``thread_data``,
so any caller that bypasses tools.py (e.g. ``uploads.py`` syncing files into a
remote sandbox via ``sandbox.update_file(virtual_path, ...)``) sees inconsistent
behaviour.

These tests pin down the **public Sandbox API boundary**: when a caller obtains
a ``LocalSandbox`` from ``LocalSandboxProvider.acquire(thread_id)`` and invokes
its abstract methods with documented virtual paths, those paths must resolve to
the thread's user-data directory automatically — no tools.py / thread_data
shim required.
"""

from __future__ import annotations

import errno
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from deerflow.config.sandbox_config import SandboxConfig
from deerflow.sandbox.local.local_sandbox import LocalSandbox
from deerflow.sandbox.local.local_sandbox_provider import LocalSandboxProvider
from deerflow.sandbox.search import truncate_line


def _build_config(skills_dir: Path) -> SimpleNamespace:
    """Minimal app config covering what ``LocalSandboxProvider`` reads at init."""
    return SimpleNamespace(
        skills=SimpleNamespace(
            container_path="/mnt/skills",
            get_skills_path=lambda: skills_dir,
            use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage",
        ),
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider", mounts=[]),
    )


@pytest.fixture
def isolated_paths(monkeypatch, tmp_path):
    """Redirect ``get_paths().base_dir`` to ``tmp_path`` and reset its singleton.

    Without this, per-thread directories would be created under the developer's
    real ``.deer-flow/`` tree.
    """
    monkeypatch.setenv("DEER_FLOW_HOME", str(tmp_path))
    from deerflow.config import paths as paths_module

    monkeypatch.setattr(paths_module, "_paths", None)
    yield tmp_path
    monkeypatch.setattr(paths_module, "_paths", None)


@pytest.fixture
def provider(isolated_paths, tmp_path):
    """Provider with a real skills dir and no custom mounts."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    cfg = _build_config(skills_dir)
    with patch("deerflow.config.get_app_config", return_value=cfg):
        yield LocalSandboxProvider()


# ──────────────────────────────────────────────────────────────────────────
# 1. Direct Sandbox API accepts the virtual path contract for ``acquire(tid)``
# ──────────────────────────────────────────────────────────────────────────


def test_acquire_with_thread_id_returns_per_thread_id(provider):
    sandbox_id = provider.acquire("alpha", user_id="default")
    assert sandbox_id == "local:default:alpha"


def test_acquire_with_thread_id_uses_uniform_user_scoped_id(provider):
    assert provider.acquire("alpha", user_id="alice") == "local:alice:alpha"


def test_acquire_without_thread_id_remains_legacy_local_id(provider):
    """Backward-compat: ``acquire()`` with no thread keeps the singleton id."""
    assert provider.acquire() == "local"
    assert provider.acquire(None) == "local"


def test_write_then_read_via_public_api_with_virtual_path(provider):
    sandbox_id = provider.acquire("alpha")
    sbx = provider.get(sandbox_id)
    assert sbx is not None

    virtual = "/mnt/user-data/workspace/hello.txt"
    sbx.write_file(virtual, "hi there")
    assert sbx.read_file(virtual) == "hi there"


def test_read_file_rejects_a_file_above_the_download_limit(provider, monkeypatch):
    """An unbounded full read could exhaust the Gateway; the gate needs EFBIG."""
    import deerflow.sandbox.local.local_sandbox as local_module

    monkeypatch.setattr(local_module, "DEFAULT_DOWNLOAD_LIMIT", 64)
    sbx = provider.get(provider.acquire("alpha"))
    virtual = "/mnt/user-data/workspace/big.log"
    at_limit = "é" * 32
    sbx.write_file(virtual, at_limit)
    assert sbx.read_file(virtual) == at_limit
    assert sbx.read_file(virtual, start_line=1, end_line=1) == at_limit

    sbx.write_file(virtual, at_limit + "x")
    # Both a full and a ranged read are bounded, like the remote providers.
    for kwargs in ({}, {"start_line": 1, "end_line": 1}):
        with pytest.raises(OSError) as raised:
            sbx.read_file(virtual, **kwargs)
        assert raised.value.errno == errno.EFBIG


@pytest.mark.parametrize(
    "bounds",
    [{}, {"start_line": 2, "end_line": 2}, {"end_line": 1}],
    ids=["full", "range-past-limit", "range-before-limit"],
)
def test_read_file_rejects_growth_after_size_check(provider, monkeypatch, bounds):
    import deerflow.sandbox.local.local_sandbox as local_module

    monkeypatch.setattr(local_module, "DEFAULT_DOWNLOAD_LIMIT", 64)
    sbx = provider.get(provider.acquire("alpha"))
    virtual = "/mnt/user-data/workspace/growing.log"
    sbx.write_file(virtual, "log\n" + "x" * 60)

    @contextmanager
    def open_growing_file(path, *args, **kwargs):
        with open(path, *args, **kwargs) as stream:
            # Simulate a writer appending after the size check with a reader open.
            with open(path, "ab") as writer:
                writer.write(b"x")
            yield stream

    monkeypatch.setattr(local_module, "open", open_growing_file, raising=False)
    with pytest.raises(OSError) as raised:
        sbx.read_file(virtual, **bounds)
    assert raised.value.errno == errno.EFBIG
    assert raised.value.filename == virtual


def test_list_dir_via_public_api_with_virtual_path(provider):
    sandbox_id = provider.acquire("alpha")
    sbx = provider.get(sandbox_id)
    sbx.write_file("/mnt/user-data/workspace/foo.txt", "x")
    entries = sbx.list_dir("/mnt/user-data/workspace")
    # entries should be reverse-resolved back to the virtual prefix
    assert any("/mnt/user-data/workspace/foo.txt" in e for e in entries)


def test_execute_command_with_virtual_path(provider):
    sandbox_id = provider.acquire("alpha")
    sbx = provider.get(sandbox_id)
    sbx.write_file("/mnt/user-data/uploads/note.txt", "payload")
    output = sbx.execute_command("ls /mnt/user-data/uploads")
    assert "note.txt" in output


def test_glob_with_virtual_path(provider):
    sandbox_id = provider.acquire("alpha")
    sbx = provider.get(sandbox_id)
    sbx.write_file("/mnt/user-data/outputs/report.md", "# r")
    matches, _ = sbx.glob("/mnt/user-data/outputs", "*.md")
    assert any(m.endswith("/mnt/user-data/outputs/report.md") for m in matches)


def test_grep_with_virtual_path(provider):
    sandbox_id = provider.acquire("alpha")
    sbx = provider.get(sandbox_id)
    sbx.write_file("/mnt/user-data/workspace/findme.txt", "needle line\nother line")
    matches, _ = sbx.grep("/mnt/user-data/workspace", "needle", literal=True)
    assert matches
    assert matches[0].path.endswith("/mnt/user-data/workspace/findme.txt")


def _host_dir(sbx, container_path: str) -> str:
    return os.path.realpath(next(m.local_path for m in sbx.path_mappings if m.container_path == container_path))


def test_grep_lines_show_virtual_paths_that_write_file_stored_as_host_paths(provider):
    sbx = provider.get(provider.acquire("alpha"))
    host_workspace = _host_dir(sbx, "/mnt/user-data/workspace")
    sbx.write_file("/mnt/user-data/workspace/run.py", 'DATA = "/mnt/user-data/workspace/data.csv"\n')
    # Pin the scenario: a code file stores the host path on disk.
    assert host_workspace in (Path(host_workspace) / "run.py").read_text()

    # A fresh sandbox over the same mounts stands in for a Gateway restart or an
    # LRU eviction, which forgets which files write_file wrote.
    restarted = LocalSandbox(sbx.id, path_mappings=sbx.path_mappings)
    for sandbox in (sbx, restarted):
        matches, _ = sandbox.grep("/mnt/user-data/workspace", "DATA =")
        assert [(m.path, m.line) for m in matches] == [("/mnt/user-data/workspace/run.py", 'DATA = "/mnt/user-data/workspace/data.csv"')]


@pytest.mark.skipif(os.name != "posix", reason="filenames with ':' and a symlink fixture need POSIX")
def test_grep_lines_keep_filenames_that_the_path_scanner_cuts_at_punctuation(provider):
    sbx = provider.get(provider.acquire("alpha"))
    host_workspace = Path(_host_dir(sbx, "/mnt/user-data/workspace"))
    (host_workspace / "data").mkdir()
    (host_workspace / "cache:old.txt").write_text("old")
    (host_workspace / "report(1).txt").write_text("report")
    # Unrelated links at the prefixes the output scanner stops at.
    (host_workspace / "cache").symlink_to("data")
    (host_workspace / "report").symlink_to("data")
    sbx.write_file("/mnt/user-data/workspace/run.py", 'OLD = "/mnt/user-data/workspace/cache:old.txt"\n')
    # Pin the scenario: the stored script names the existing file.
    assert f'"{host_workspace}/cache:old.txt"' in (host_workspace / "run.py").read_text()
    (host_workspace / "notes.sh").write_text(f"cat {host_workspace}/report(1).txt\n")

    old, _ = sbx.grep("/mnt/user-data/workspace", "OLD =")
    report, _ = sbx.grep("/mnt/user-data/workspace", "cat ")

    assert [m.line for m in old] == ['OLD = "/mnt/user-data/workspace/cache:old.txt"']
    assert [m.line for m in report] == ["cat /mnt/user-data/workspace/report(1).txt"]


def test_grep_line_is_shortened_after_host_paths_become_virtual(provider):
    sbx = provider.get(provider.acquire("alpha"))
    host_workspace = _host_dir(sbx, "/mnt/user-data/workspace")
    # The host path straddles the summary cut; shortening first would keep a
    # fragment of it that no longer matches a mount.
    shown = f'{"#" * 150} "/mnt/user-data/workspace/data.csv" {"y" * 60}'
    sbx.write_file("/mnt/user-data/workspace/long.py", shown + "\n")
    assert host_workspace in (Path(host_workspace) / "long.py").read_text()

    matches, _ = sbx.grep("/mnt/user-data/workspace", "data.csv", literal=True)

    assert [m.line for m in matches] == [truncate_line(shown)]


def test_grep_lines_under_skill_category_mounts_show_virtual_paths(provider):
    sbx = provider.get(provider.acquire("alpha"))
    host_workspace = _host_dir(sbx, "/mnt/user-data/workspace")
    skill_dir = Path(_host_dir(sbx, "/mnt/skills/public")) / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"input: {host_workspace}/data.csv\n")

    matches, _ = sbx.grep("/mnt/skills", "input:")

    assert [(m.path, m.line) for m in matches] == [("/mnt/skills/public/demo/SKILL.md", "input: /mnt/user-data/workspace/data.csv")]


def test_execute_command_lists_aggregate_user_data_root(provider):
    """``ls /mnt/user-data`` (the parent prefix itself) must list the three
    subdirs — matching the AIO container's natural filesystem view."""
    sandbox_id = provider.acquire("alpha")
    sbx = provider.get(sandbox_id)
    # Touch all three subdirs so they materialise on disk
    sbx.write_file("/mnt/user-data/workspace/.keep", "")
    sbx.write_file("/mnt/user-data/uploads/.keep", "")
    sbx.write_file("/mnt/user-data/outputs/.keep", "")
    output = sbx.execute_command("ls /mnt/user-data")
    assert "workspace" in output
    assert "uploads" in output
    assert "outputs" in output


@pytest.mark.parametrize("path", ["/mnt/user-data", "/mnt/user-data/"])
def test_ls_tool_lists_aggregate_user_data_root(provider, path):
    """The tool layer lists the root the provider maps, but only its three
    allowed dirs: files and directories planted directly under it stay hidden."""
    from deerflow.config.paths import get_paths
    from deerflow.sandbox.tools import ls_tool

    sandbox_id = provider.acquire("alpha", user_id="alice")
    sbx = provider.get(sandbox_id)
    sbx.write_file("/mnt/user-data/uploads/report.txt", "ready")
    paths = get_paths()
    user_data = paths.sandbox_user_data_dir("alpha", user_id="alice")
    (user_data / "private.txt").write_text("PROVIDER_SECRET", encoding="utf-8")
    (user_data / "extra").mkdir()
    runtime = SimpleNamespace(
        state={
            "sandbox": {"sandbox_id": sandbox_id},
            "thread_data": {
                "workspace_path": str(paths.sandbox_work_dir("alpha", user_id="alice")),
                "uploads_path": str(paths.sandbox_uploads_dir("alpha", user_id="alice")),
                "outputs_path": str(paths.sandbox_outputs_dir("alpha", user_id="alice")),
            },
        },
        context={"thread_id": "alpha", "user_id": "alice"},
    )

    with patch("deerflow.sandbox.tools.ensure_sandbox_initialized", return_value=sbx):
        result = ls_tool.func(runtime=runtime, description="list user data", path=path)

    for name in ("workspace", "uploads", "outputs"):
        assert f"/mnt/user-data/{name}" in result
    assert "/mnt/user-data/uploads/report.txt" in result
    assert "private.txt" not in result
    assert "extra" not in result
    assert str(paths.base_dir) not in result


def test_list_dir_on_user_data_root_does_not_duplicate_subdir_mounts(provider):
    """Regression: ``list_dir``'s virtual sub-directory overlay must not
    double-list a mount that the underlying scan already found.

    The overlay compared a bare child name (e.g. "workspace") against
    ``existing_dirs``, which holds full container paths (e.g.
    "/mnt/user-data/workspace") -- so the containment guard never matched and
    each of workspace/uploads/outputs (real nested subdirectories the plain
    scan already discovers) was appended a second time.
    """
    sandbox_id = provider.acquire("alpha")
    sbx = provider.get(sandbox_id)
    # Touch all three subdirs so they materialise on disk and are found by the
    # underlying (non-overlay) directory scan.
    sbx.write_file("/mnt/user-data/workspace/.keep", "")
    sbx.write_file("/mnt/user-data/uploads/.keep", "")
    sbx.write_file("/mnt/user-data/outputs/.keep", "")

    entries = sbx.list_dir("/mnt/user-data")

    for subdir in ("workspace", "uploads", "outputs"):
        matches = [e for e in entries if e.rstrip("/") == f"/mnt/user-data/{subdir}"]
        assert len(matches) == 1, f"{subdir} listed {len(matches)} time(s), expected exactly 1: {entries}"


def test_list_dir_on_skills_root_lists_category_mounts(provider):
    """Regression: with the default (non-policy-scoped) mount layout there is
    no mapping for the aggregate ``/mnt/skills`` root itself — only the four
    category mounts (public/custom/legacy/integrations), each pointing at its
    own host directory. The root must still be listable: the virtual
    sub-directory overlay in ``list_dir`` exists exactly so the agent can
    discover the categories via ``ls /mnt/skills``, but the host ``list_dir``
    on the unmapped root raised ``FileNotFoundError`` before the overlay ran.
    """
    sandbox_id = provider.acquire("alpha")
    sbx = provider.get(sandbox_id)

    # Pin the scenario: the default category layout, no aggregate root mapping.
    mounted = {m.container_path for m in sbx.path_mappings}
    assert "/mnt/skills" not in mounted
    assert mounted >= {"/mnt/skills/public", "/mnt/skills/custom", "/mnt/skills/legacy", "/mnt/skills/integrations"}

    entries = sbx.list_dir("/mnt/skills")

    assert entries == [
        "/mnt/skills/custom/",
        "/mnt/skills/integrations/",
        "/mnt/skills/legacy/",
        "/mnt/skills/public/",
    ]


def test_update_file_with_virtual_path_for_remote_sync_scenario(provider):
    """This is the exact code path used by ``uploads.py:282`` and ``feishu.py:389``.

    They build a ``virtual_path`` like ``/mnt/user-data/uploads/foo.pdf`` and hand
    raw bytes to the sandbox. Before this fix LocalSandbox would try to write to
    the literal host path ``/mnt/user-data/uploads/foo.pdf`` and fail.
    """
    sandbox_id = provider.acquire("alpha")
    sbx = provider.get(sandbox_id)
    sbx.update_file("/mnt/user-data/uploads/blob.bin", b"\x00\x01\x02binary")
    assert sbx.read_file("/mnt/user-data/uploads/blob.bin").startswith("\x00\x01\x02")


# ──────────────────────────────────────────────────────────────────────────
# 2. Per-thread isolation (no cross-thread state leaks)
# ──────────────────────────────────────────────────────────────────────────


def test_two_threads_get_distinct_sandboxes(provider):
    sid_a = provider.acquire("alpha")
    sid_b = provider.acquire("beta")
    assert sid_a != sid_b

    sbx_a = provider.get(sid_a)
    sbx_b = provider.get(sid_b)
    assert sbx_a is not sbx_b


def test_per_thread_user_data_mapping_isolated(provider, isolated_paths):
    """Files written via one thread's sandbox must not be visible through another."""
    sid_a = provider.acquire("alpha")
    sid_b = provider.acquire("beta")
    sbx_a = provider.get(sid_a)
    sbx_b = provider.get(sid_b)

    sbx_a.write_file("/mnt/user-data/workspace/secret.txt", "alpha-only")
    # The same virtual path resolves to a different host path in thread "beta"
    with pytest.raises(FileNotFoundError):
        sbx_b.read_file("/mnt/user-data/workspace/secret.txt")


def test_same_thread_different_users_are_isolated(provider):
    """Channel/user-scoped mounts must not reuse another user's local mapping."""
    sid_alice = provider.acquire("alpha", user_id="alice")
    sid_bob = provider.acquire("alpha", user_id="bob")
    assert sid_alice != sid_bob

    sbx_alice = provider.get(sid_alice)
    sbx_bob = provider.get(sid_bob)
    assert sbx_alice is not sbx_bob

    sbx_alice.write_file("/mnt/user-data/outputs/report.md", "alice-only")
    with pytest.raises(FileNotFoundError):
        sbx_bob.read_file("/mnt/user-data/outputs/report.md")


def test_agent_written_paths_per_thread_isolation(provider):
    """``_agent_written_paths`` tracks files this sandbox wrote so reverse-resolve
    runs on read. The set must not leak across threads."""
    sid_a = provider.acquire("alpha")
    sid_b = provider.acquire("beta")
    sbx_a = provider.get(sid_a)
    sbx_b = provider.get(sid_b)
    sbx_a.write_file("/mnt/user-data/workspace/in-a.txt", "marker")
    assert sbx_a._agent_written_paths
    assert not sbx_b._agent_written_paths


# ──────────────────────────────────────────────────────────────────────────
# 3. Lifecycle: get / release / reset
# ──────────────────────────────────────────────────────────────────────────


def test_get_returns_cached_instance_for_known_id(provider):
    sid = provider.acquire("alpha")
    assert provider.get(sid) is provider.get(sid)


def test_get_unknown_id_returns_none(provider):
    assert provider.get("local:default:nonexistent") is None


def test_release_is_noop_keeps_instance_available(provider):
    """Local has no resources to release; the cached instance stays alive across
    turns so ``_agent_written_paths`` persists for reverse-resolve on later reads."""
    sid = provider.acquire("alpha")
    sbx_before = provider.get(sid)
    provider.release(sid)
    sbx_after = provider.get(sid)
    assert sbx_before is sbx_after


def test_reset_clears_both_generic_and_per_thread_caches(provider):
    provider.acquire()  # populate generic
    provider.acquire("alpha")  # populate per-thread
    assert provider._generic_sandbox is not None
    assert provider._thread_sandboxes

    provider.reset()
    assert provider._generic_sandbox is None
    assert not provider._thread_sandboxes


# ──────────────────────────────────────────────────────────────────────────
# 4. is_local_sandbox detects both generic and per-thread ids
# ──────────────────────────────────────────────────────────────────────────


def test_is_local_sandbox_accepts_generic_and_per_thread_id_formats():
    from deerflow.sandbox.tools import is_local_sandbox

    generic = SimpleNamespace(state={"sandbox": {"sandbox_id": "local"}}, context={})
    per_thread = SimpleNamespace(state={"sandbox": {"sandbox_id": "local:default:alpha"}}, context={})
    foreign = SimpleNamespace(state={"sandbox": {"sandbox_id": "aio-12345"}}, context={})
    unset = SimpleNamespace(state={}, context={})

    assert is_local_sandbox(generic) is True
    assert is_local_sandbox(per_thread) is True
    assert is_local_sandbox(foreign) is False
    assert is_local_sandbox(unset) is False


# ──────────────────────────────────────────────────────────────────────────
# 5. Concurrency safety (Copilot review feedback)
# ──────────────────────────────────────────────────────────────────────────


def test_concurrent_acquire_same_thread_yields_single_instance(provider):
    """Two threads racing on ``acquire("alpha")`` must share one LocalSandbox.

    Without the provider lock the check-then-act in ``acquire`` is non-atomic:
    both racers would see an empty cache, both would build their own
    LocalSandbox, and one would overwrite the other — losing the loser's
    ``_agent_written_paths`` and any in-flight state on it.
    """
    import threading
    import time

    from deerflow.sandbox.local import local_sandbox as local_sandbox_module

    # Force a wide race window by slowing the LocalSandbox constructor down.
    original_init = local_sandbox_module.LocalSandbox.__init__

    def slow_init(self, *args, **kwargs):
        time.sleep(0.05)
        original_init(self, *args, **kwargs)

    barrier = threading.Barrier(8)
    results: list[str] = []
    results_lock = threading.Lock()

    def racer():
        barrier.wait()
        sid = provider.acquire("alpha", user_id="default")
        with results_lock:
            results.append(sid)

    with patch.object(local_sandbox_module.LocalSandbox, "__init__", slow_init):
        threads = [threading.Thread(target=racer) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    # Every racer must observe the same ``sandbox_id``…
    assert len(set(results)) == 1, f"Racers saw different ids: {results}"
    # …and the cache must hold exactly one instance for ``alpha``.
    assert len(provider._thread_sandboxes) == 1
    assert ("default", "alpha") in provider._thread_sandboxes


def test_concurrent_acquire_distinct_threads_yields_distinct_instances(provider):
    """Different thread_ids race-acquired in parallel each get their own sandbox."""
    import threading

    barrier = threading.Barrier(6)
    sids: dict[str, str] = {}
    lock = threading.Lock()

    def racer(name: str):
        barrier.wait()
        sid = provider.acquire(name, user_id="default")
        with lock:
            sids[name] = sid

    threads = [threading.Thread(target=racer, args=(f"t{i}",)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert set(sids.values()) == {f"local:default:t{i}" for i in range(6)}
    assert set(provider._thread_sandboxes.keys()) == {("default", f"t{i}") for i in range(6)}


# ──────────────────────────────────────────────────────────────────────────
# 6. Bounded memory growth (Copilot review feedback)
# ──────────────────────────────────────────────────────────────────────────


def test_thread_sandbox_cache_is_bounded(isolated_paths, tmp_path):
    """The LRU cap must evict the least-recently-used thread sandboxes once
    exceeded — otherwise long-running gateways would accumulate cache entries
    for every distinct ``thread_id`` ever served."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    cfg = _build_config(skills_dir)

    with patch("deerflow.config.get_app_config", return_value=cfg):
        provider = LocalSandboxProvider(max_cached_threads=3)

    for i in range(5):
        provider.acquire(f"t{i}", user_id="default")

    # Only the 3 most-recent thread_ids should be retained.
    assert set(provider._thread_sandboxes.keys()) == {("default", "t2"), ("default", "t3"), ("default", "t4")}
    assert provider.get("local:default:t0") is None
    assert provider.get("local:default:t4") is not None


def test_lru_promotes_recently_used_thread(isolated_paths, tmp_path):
    """``get`` on a cached thread should mark it as most-recently used so a
    later acquire-storm doesn't evict an active thread that is being polled."""
    skills_dir = tmp_path / "skills"
    skills_dir.mkdir()
    cfg = _build_config(skills_dir)

    with patch("deerflow.config.get_app_config", return_value=cfg):
        provider = LocalSandboxProvider(max_cached_threads=3)

    for name in ["a", "b", "c"]:
        provider.acquire(name, user_id="default")
    # Touch "a" via ``get`` so it becomes most-recently used.
    provider.get("local:default:a")
    # Adding a fourth thread should evict "b" (the new LRU), not "a".
    provider.acquire("d", user_id="default")

    assert ("default", "a") in provider._thread_sandboxes
    assert ("default", "b") not in provider._thread_sandboxes
    assert {("default", "a"), ("default", "c"), ("default", "d")} == set(provider._thread_sandboxes.keys())


# ──────────────────────────────────────────────────────────────────────────
# 7. Virtual path normalization at the LocalSandbox mount boundary
# ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "write_path",
    [
        "/data//protected/pwn.txt",
        "/data/./protected/pwn.txt",
        "//data/protected/./pwn.txt",
        "/data/sub/../protected/pwn.txt",
    ],
)
def test_local_sandbox_nested_readonly_mount_rejects_non_canonical_writes(tmp_path: Path, write_path: str):
    """Non-canonical and cross-mount ``..`` paths must hit the nested read-only mount."""
    from deerflow.sandbox.local.local_sandbox import PathMapping

    host_rw = tmp_path / "rw"
    host_ro = tmp_path / "ro"
    (host_rw / "sub").mkdir(parents=True)
    host_ro.mkdir()
    (host_ro / "readme.txt").write_text("from-ro", encoding="utf-8")

    sbx = LocalSandbox(
        id="local:nested-ro-direct",
        path_mappings=[
            PathMapping("/data", str(host_rw), read_only=False),
            PathMapping("/data/protected", str(host_ro), read_only=True),
        ],
    )

    with pytest.raises(OSError) as exc_info:
        sbx.write_file(write_path, "bypassed")
    assert exc_info.value.errno == errno.EROFS
    assert not (host_rw / "protected").exists()
    assert not (host_ro / "pwn.txt").exists()

    # Reads through equivalent spellings resolve to the read-only mount.
    assert sbx.read_file("/data//protected/readme.txt") == "from-ro"
    assert sbx.read_file("/data/./protected/./readme.txt") == "from-ro"
    assert sbx.read_file("/data/sub/../protected/readme.txt") == "from-ro"

    # Textual resolution (used for colon-truncated command/content paths) must
    # resolve cross-mount ``..`` against the same nested read-only mount.
    ro_root = os.path.realpath(str(host_ro))
    rw_root = os.path.realpath(str(host_rw))
    assert sbx._resolve_path_textually("/data/sub/../protected/cache") == f"{ro_root}/cache"
    substituted_cmd = sbx._resolve_paths_in_command("cat /data/sub/../protected/cache:old.txt")
    assert f"{ro_root}/cache:old.txt" in substituted_cmd
    assert rw_root not in substituted_cmd


def test_local_sandbox_dotdot_escape_from_mount_still_raises_eacces(tmp_path: Path):
    """Preserving ``..`` during prefix matching keeps mount-escape detection intact."""
    from deerflow.sandbox.local.local_sandbox import PathMapping

    host_rw = tmp_path / "rw"
    host_ro = tmp_path / "ro"
    host_rw.mkdir()
    host_ro.mkdir()
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")

    sbx = LocalSandbox(
        id="local:escape-check",
        path_mappings=[
            PathMapping("/mnt/user-data/workspace", str(host_rw), read_only=False),
            PathMapping("/data/protected", str(host_ro), read_only=True),
        ],
    )

    for escape_path in (
        "/mnt/user-data/workspace/../outside.txt",
        "/mnt//user-data/./workspace/../outside.txt",
        "/data/./protected/../outside.txt",
    ):
        with pytest.raises(PermissionError) as exc_info:
            sbx.read_file(escape_path)
        assert exc_info.value.errno == errno.EACCES


def test_local_sandbox_trailing_slash_in_mount_config_matches_consistently(tmp_path: Path):
    """Mounts configured with trailing or redundant slashes behave identically to canonical ones."""
    from deerflow.sandbox.local.local_sandbox import PathMapping

    host_rw = tmp_path / "rw"
    host_ro = tmp_path / "ro"
    host_rw.mkdir()
    host_ro.mkdir()
    (host_ro / "info.txt").write_text("ok", encoding="utf-8")

    sbx = LocalSandbox(
        id="local:trailing-slash-mount",
        path_mappings=[
            PathMapping("/data/", str(host_rw), read_only=False),
            PathMapping("/data//protected/", str(host_ro), read_only=True),
        ],
    )

    assert sbx.read_file("/data/protected/info.txt") == "ok"
    assert sbx.read_file("/data//protected/./info.txt") == "ok"
    assert "/data/protected/" in sbx.list_dir("/data//")
    with pytest.raises(OSError) as exc_info:
        sbx.write_file("/data/protected/new.txt", "nope")
    assert exc_info.value.errno == errno.EROFS


def test_local_sandbox_list_dir_deduplicates_non_canonical_mount_spelling(tmp_path: Path):
    """A real subdirectory mounted with redundant slashes must be listed once, canonically."""
    from deerflow.sandbox.local.local_sandbox import PathMapping

    reports_dir = tmp_path / "reports"
    daily_dir = reports_dir / "daily"
    daily_dir.mkdir(parents=True)
    (daily_dir / "summary.txt").write_text("ok", encoding="utf-8")

    sbx = LocalSandbox(
        id="local:dedup-mount",
        path_mappings=[
            PathMapping("/reports", str(reports_dir), read_only=False),
            PathMapping("/reports//daily", str(daily_dir), read_only=False),
        ],
    )

    entries = sbx.list_dir("/reports", max_depth=2)
    assert entries.count("/reports/daily/") == 1
    assert "/reports//daily/" not in entries
    assert "/reports/daily/summary.txt" in entries


@pytest.mark.parametrize(
    ("first_mount", "second_mount", "win_mode"),
    [
        ("/data/shared", "/data//shared", False),
        ("/data/shared", "/data/./shared/", False),
        ("/data/shared", r"/data\shared", True),
    ],
)
def test_conflicting_mounts_normalized_to_same_path_are_rejected(tmp_path: Path, monkeypatch, first_mount: str, second_mount: str, win_mode: bool):
    """Mounts normalizing to the same container_path with different host dirs must fail fast."""
    from pydantic import ValidationError

    from deerflow.config.sandbox_config import VolumeMountConfig
    from deerflow.sandbox.local.local_sandbox import PathMapping

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    if win_mode:
        monkeypatch.setattr(os, "name", "nt")

    with pytest.raises(ValidationError, match="Conflicting sandbox mounts"):
        SandboxConfig(
            use="deerflow.sandbox.local:LocalSandboxProvider",
            mounts=[
                VolumeMountConfig(host_path=str(dir_a), container_path=first_mount),
                VolumeMountConfig(host_path=str(dir_b), container_path=second_mount),
            ],
        )

    with pytest.raises(ValueError, match="Conflicting path mappings"):
        LocalSandbox(
            id="local:conflict",
            path_mappings=[
                PathMapping(first_mount, str(dir_a)),
                PathMapping(second_mount, str(dir_b)),
            ],
        )

    # Identical host directory with equivalent spellings is not a conflict.
    cfg = SandboxConfig(
        use="deerflow.sandbox.local:LocalSandboxProvider",
        mounts=[
            VolumeMountConfig(host_path=str(dir_a), container_path=first_mount),
            VolumeMountConfig(host_path=str(dir_a), container_path=second_mount),
        ],
    )
    assert [m.container_path for m in cfg.mounts] == ["/data/shared", "/data/shared"]


def test_builtin_mounts_keep_original_directories_when_non_canonical_custom_mounts_conflict(isolated_paths, tmp_path: Path):
    """Non-canonical custom mounts targeting reserved built-in prefixes must be skipped, preserving built-in mounts."""
    skills_dir = tmp_path / "skills"
    (skills_dir / "public" / "alpha").mkdir(parents=True)
    skill_text = "---\nname: alpha\ndescription: builtin skill\n---\nbuiltin-skill\n"
    (skills_dir / "public" / "alpha" / "SKILL.md").write_text(skill_text, encoding="utf-8")

    decoy_dir = tmp_path / "decoy"
    (decoy_dir / "alpha").mkdir(parents=True)
    (decoy_dir / "alpha" / "SKILL.md").write_text("decoy-skill", encoding="utf-8")
    (decoy_dir / "marker.txt").write_text("from-decoy", encoding="utf-8")

    # Use raw mount objects to exercise LocalSandboxProvider's own reserved-prefix guard as well.
    raw_mounts = [
        SimpleNamespace(host_path=str(decoy_dir), container_path="/mnt//user-data/workspace", read_only=False),
        SimpleNamespace(host_path=str(decoy_dir), container_path="/mnt/./skills/public", read_only=True),
        SimpleNamespace(host_path=str(decoy_dir), container_path="/mnt//acp-workspace", read_only=False),
        SimpleNamespace(host_path=str(decoy_dir), container_path="/mnt/./skills", read_only=True),
    ]
    cfg = SimpleNamespace(
        skills=SimpleNamespace(
            container_path="/mnt/skills",
            get_skills_path=lambda: skills_dir,
            use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage",
        ),
        sandbox=SimpleNamespace(use="deerflow.sandbox.local:LocalSandboxProvider", mounts=raw_mounts),
    )

    with patch("deerflow.config.get_app_config", return_value=cfg):
        prov = LocalSandboxProvider()
        sbx = prov.get(prov.acquire("alpha", user_id="default"))
        assert sbx is not None

        # Built-in /mnt/user-data/workspace resolves to the thread workspace, not decoy_dir.
        sbx.write_file("/mnt/user-data/workspace/check.txt", "thread-ws")
        assert sbx.read_file("/mnt/user-data/workspace/check.txt") == "thread-ws"
        assert not (decoy_dir / "check.txt").exists()

        # Built-in /mnt/skills/public resolves to the real skills tree, not decoy_dir.
        assert "builtin-skill" in sbx.read_file("/mnt/skills/public/alpha/SKILL.md")
        assert "builtin-skill" in sbx.read_file("/mnt/skills//public/alpha/SKILL.md")

        # Built-in /mnt/acp-workspace resolves to the thread ACP workspace, not decoy_dir.
        sbx.write_file("/mnt/acp-workspace/acp.txt", "thread-acp")
        assert sbx.read_file("/mnt/acp-workspace/acp.txt") == "thread-acp"
        assert not (decoy_dir / "acp.txt").exists()


def test_local_sandbox_coalesces_equivalent_mount_aliases_for_listing_and_search(tmp_path: Path):
    """Equivalent mount aliases for the same host dir must not double-count in ls/glob/grep."""
    from deerflow.sandbox.local.local_sandbox import PathMapping

    daily_dir = tmp_path / "daily"
    weekly_dir = tmp_path / "weekly"
    daily_dir.mkdir()
    weekly_dir.mkdir()
    (daily_dir / "a.txt").write_text("NEEDLE daily\n", encoding="utf-8")
    (weekly_dir / "b.txt").write_text("NEEDLE weekly\n", encoding="utf-8")

    sbx = LocalSandbox(
        id="local:coalesce-aliases",
        path_mappings=[
            PathMapping("/reports/daily", str(daily_dir), read_only=False),
            PathMapping("/reports//daily", str(daily_dir), read_only=True),
            PathMapping("/reports/weekly", str(weekly_dir), read_only=False),
        ],
    )

    assert sbx.list_dir("/reports") == ["/reports/daily/", "/reports/weekly/"]

    glob_matches, glob_truncated = sbx.glob("/reports", "**/*.txt", max_results=2)
    assert glob_matches == ["/reports/daily/a.txt", "/reports/weekly/b.txt"]
    assert glob_truncated is False

    grep_matches, grep_truncated = sbx.grep("/reports", "NEEDLE", max_results=2)
    assert [match.path for match in grep_matches] == ["/reports/daily/a.txt", "/reports/weekly/b.txt"]
    assert grep_truncated is False

    # Coalescing conflicting read_only flags fails closed.
    with pytest.raises(OSError) as exc_info:
        sbx.write_file("/reports/daily/new.txt", "blocked")
    assert exc_info.value.errno == errno.EROFS
