import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from deerflow.sandbox.exceptions import SandboxError
from deerflow.sandbox.local.local_sandbox import LocalSandbox
from deerflow.sandbox.tools import (
    VIRTUAL_PATH_PREFIX,
    _compiled_mask_patterns,
    _drop_disabled_skill_paths,
    _extract_skill_name_from_skills_path,
    _get_custom_mount_for_path,
    _get_custom_mounts,
    _is_acp_workspace_path,
    _is_custom_mount_path,
    _is_skills_path,
    _mask_source_roots,
    _reject_path_traversal,
    _resolve_acp_workspace_path,
    _resolve_and_validate_user_data_path,
    _resolve_skills_path,
    bash_tool,
    ls_tool,
    mask_local_paths_in_output,
    replace_virtual_path,
    replace_virtual_paths_in_command,
    str_replace_tool,
    validate_local_bash_command_paths,
    validate_local_tool_path,
    write_file_tool,
)

_THREAD_DATA = {
    "workspace_path": "/tmp/deer-flow/threads/t1/user-data/workspace",
    "uploads_path": "/tmp/deer-flow/threads/t1/user-data/uploads",
    "outputs_path": "/tmp/deer-flow/threads/t1/user-data/outputs",
}


# ---------- replace_virtual_path ----------


def test_replace_virtual_path_maps_virtual_root_and_subpaths() -> None:
    assert Path(replace_virtual_path("/mnt/user-data/workspace/a.txt", _THREAD_DATA)).as_posix() == "/tmp/deer-flow/threads/t1/user-data/workspace/a.txt"
    assert Path(replace_virtual_path("/mnt/user-data", _THREAD_DATA)).as_posix() == "/tmp/deer-flow/threads/t1/user-data"


def test_replace_virtual_path_preserves_trailing_slash() -> None:
    """Trailing slash must survive virtual-to-actual path replacement.

    Regression: '/mnt/user-data/workspace/' was previously returned without
    the trailing slash, causing string concatenations like
    output_dir + 'file.txt' to produce a missing-separator path.
    """
    result = replace_virtual_path("/mnt/user-data/workspace/", _THREAD_DATA)
    assert result.endswith("/"), f"Expected trailing slash, got: {result!r}"
    assert result == "/tmp/deer-flow/threads/t1/user-data/workspace/"


def test_replace_virtual_path_preserves_trailing_slash_windows_style() -> None:
    """Trailing slash must be preserved as backslash when actual_base is Windows-style.

    If actual_base uses backslash separators, appending '/' would produce a
    mixed-separator path.  The separator must match the style of actual_base.
    """
    win_thread_data = {
        "workspace_path": r"C:\deer-flow\threads\t1\user-data\workspace",
        "uploads_path": r"C:\deer-flow\threads\t1\user-data\uploads",
        "outputs_path": r"C:\deer-flow\threads\t1\user-data\outputs",
    }
    result = replace_virtual_path("/mnt/user-data/workspace/", win_thread_data)
    assert result.endswith("\\"), f"Expected trailing backslash for Windows path, got: {result!r}"
    assert "/" not in result, f"Mixed separators in Windows path: {result!r}"


def test_replace_virtual_path_preserves_windows_style_for_nested_subdir_trailing_slash() -> None:
    """Nested Windows-style subdirectories must keep backslashes throughout."""
    win_thread_data = {
        "workspace_path": r"C:\deer-flow\threads\t1\user-data\workspace",
        "uploads_path": r"C:\deer-flow\threads\t1\user-data\uploads",
        "outputs_path": r"C:\deer-flow\threads\t1\user-data\outputs",
    }
    result = replace_virtual_path("/mnt/user-data/workspace/subdir/", win_thread_data)
    assert result == "C:\\deer-flow\\threads\\t1\\user-data\\workspace\\subdir\\"
    assert "/" not in result, f"Mixed separators in Windows path: {result!r}"


def test_replace_virtual_paths_in_command_preserves_trailing_slash() -> None:
    """Trailing slash on a virtual path inside a command must be preserved."""
    cmd = """python -c "output_dir = '/mnt/user-data/workspace/'; print(output_dir + 'some_file.txt')\""""
    result = replace_virtual_paths_in_command(cmd, _THREAD_DATA)
    assert "/tmp/deer-flow/threads/t1/user-data/workspace/" in result, f"Trailing slash lost in: {result!r}"


# ---------- mask_local_paths_in_output ----------


def test_mask_local_paths_in_output_hides_host_paths() -> None:
    output = "Created: /tmp/deer-flow/threads/t1/user-data/workspace/result.txt"
    masked = mask_local_paths_in_output(output, _THREAD_DATA)

    assert "/tmp/deer-flow/threads/t1/user-data" not in masked
    assert "/mnt/user-data/workspace/result.txt" in masked


def test_mask_local_paths_in_output_hides_skills_host_paths() -> None:
    """Skills host paths in bash output should be masked to virtual paths."""
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
    ):
        output = "Reading: /home/user/deer-flow/skills/public/bootstrap/SKILL.md"
        masked = mask_local_paths_in_output(output, _THREAD_DATA)

        assert "/home/user/deer-flow/skills" not in masked
        assert "/mnt/skills/public/bootstrap/SKILL.md" in masked


@pytest.mark.parametrize("suffix", ["-extra/data.txt", "2/x", ".bak", "foo", "_backup/y"])
def test_mask_local_paths_does_not_match_inside_longer_sibling(suffix: str) -> None:
    """A host base must not match inside a sibling that merely shares its prefix.

    The trailing group needs a separator to consume anything, so without a
    segment-boundary lookahead the regex matches the bare base and
    ``replace_match`` takes its ``matched_path == base`` branch -- rewriting
    ``.../skills-extra/data.txt`` to ``/mnt/skills-extra/data.txt``, a container
    path forward resolution refuses to map back. Reverse-direction mirror of
    ``LocalSandbox._reverse_output_patterns`` (#4035).
    """
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
    ):
        output = f"found /home/user/deer-flow/skills{suffix}"
        masked = mask_local_paths_in_output(output, None)

        assert masked == output
        assert "/mnt/skills" not in masked


@pytest.mark.parametrize("suffix", ["-backup/hello.py", "2/hello.py", ".old", "_tmp/x"])
def test_mask_local_paths_does_not_match_inside_longer_acp_sibling(suffix: str) -> None:
    """Same bug, second source: the ACP workspace has no enclosing virtual root.

    ``_compiled_mask_patterns`` builds every source's matcher, so the ACP
    workspace carried the same defect as skills -- and unlike user-data (see
    below) nothing maps its parent, so ``/mnt/acp-workspace-backup/hello.py``
    is unresolvable in both directions.
    """
    acp_host = "/home/user/.deer-flow/acp-workspace"
    with patch("deerflow.sandbox.tools._get_acp_workspace_host_path", return_value=acp_host):
        output = f"copied {acp_host}{suffix}"
        masked = mask_local_paths_in_output(output, _THREAD_DATA)

        assert masked == output
        assert "/mnt/acp-workspace" not in masked


@pytest.mark.parametrize("suffix", ["2/report.txt", ".bak/report.txt", "-old"])
def test_mask_local_paths_user_data_sibling_is_carried_by_the_virtual_root(suffix: str) -> None:
    """User-data siblings are benign -- and must stay that way.

    ``_thread_virtual_to_actual_mappings`` also maps the virtual root
    ``/mnt/user-data`` to the three dirs' common parent, so a sibling of
    ``outputs`` is still *inside* a mount and has a real virtual path. Whichever
    pattern wins -- the bare ``outputs`` base (pre-#4053) or the root (post-) --
    the string is the same, so the boundary changes nothing here.

    Green on ``main`` too: this is not a bug anchor, it guards the boundary from
    being narrowed into one that would stop translating a mapped path.
    """
    masked = mask_local_paths_in_output(f"wrote /tmp/deer-flow/threads/t1/user-data/outputs{suffix}", _THREAD_DATA)

    assert masked == f"wrote /mnt/user-data/outputs{suffix}"
    assert replace_virtual_path(f"/mnt/user-data/outputs{suffix}", _THREAD_DATA) == f"/tmp/deer-flow/threads/t1/user-data/outputs{suffix}"


@pytest.mark.parametrize(
    ("boundary", "expected"),
    [
        (", done", "/mnt/skills, done"),
        (":/other", "/mnt/skills:/other"),
        (" tail", "/mnt/skills tail"),
        ('"quoted', '/mnt/skills"quoted'),
        # A backslash is consumed by the trailing group (Windows paths match in
        # full, separator normalised) rather than acting as a terminator -- but
        # it must still reach the trailing group, which needs the lookahead to
        # admit it first.
        ("\\win", "/mnt/skills/win"),
    ],
)
def test_mask_local_paths_still_matches_base_before_non_slash_boundaries(boundary: str, expected: str) -> None:
    """The lookahead must not narrow away boundaries that translate today.

    This runs over arbitrary command output, where a base can legitimately be
    followed by a comma (prose), a colon (PATH-style concatenation) or a
    backslash (Windows separator). Borrowing the shell-oriented class from
    ``_command_pattern`` -- ``(?=/|$|[\\s"';&|<>()])`` -- admits none of the
    three, so the lookahead would fail and the raw host path would be emitted.
    """
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
    ):
        masked = mask_local_paths_in_output(f"root is /home/user/deer-flow/skills{boundary}", None)

        assert masked == f"root is {expected}"
        assert "/home/user/deer-flow/skills" not in masked


# Every redundant masking pass -- separator variants, the realpath spelling, the
# ``/mnt/user-data`` root mapping, ``LocalSandbox``'s own reverse resolution --
# happened to recover one swallowed entry, which hid the leak for short lists.
# The lists below outnumber those passes on every platform.
_PATH_LIST_ENTRIES = 8


def test_mask_local_paths_masks_every_entry_of_a_colon_joined_path_list() -> None:
    """Both source kinds: skills use the compiled regex, user-data the scanner."""
    skills = "/home/user/deer-flow/skills"
    workspace = _THREAD_DATA["workspace_path"]
    hosts = [f"{skills}/s{i}/bin" for i in range(_PATH_LIST_ENTRIES)] + [f"{workspace}/w{i}/bin" for i in range(_PATH_LIST_ENTRIES)]
    virtuals = [f"/mnt/skills/s{i}/bin" for i in range(_PATH_LIST_ENTRIES)] + [f"/mnt/user-data/workspace/w{i}/bin" for i in range(_PATH_LIST_ENTRIES)]

    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value=skills),
    ):
        masked = mask_local_paths_in_output("PATH=" + ":".join([*hosts, "/usr/bin"]), _THREAD_DATA)

    assert masked == "PATH=" + ":".join([*virtuals, "/usr/bin"])


@pytest.mark.parametrize("prefix", ["", "cwd: ", "see "])
def test_mask_local_paths_translates_a_bare_base_at_end_of_output(prefix: str) -> None:
    """``$`` is load-bearing: output ending exactly at a host base still masks.

    Without it the lookahead fails and the raw host path is handed to the model
    -- the leak this function exists to prevent.
    """
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
    ):
        masked = mask_local_paths_in_output(f"{prefix}/home/user/deer-flow/skills", None)

        assert masked == f"{prefix}/mnt/skills"
        assert "/home/user/deer-flow/skills" not in masked


def test_mask_local_paths_compiled_patterns_are_cached() -> None:
    """The compiled patterns for a given source set are built once and reused
    (mask runs once per glob/grep match, so this avoids per-match recompiles)."""
    sources = (("/tmp/deer-flow/threads/t1/user-data/workspace", "/mnt/user-data/workspace"),)
    first = _compiled_mask_patterns(sources)
    second = _compiled_mask_patterns(sources)
    assert first is second  # cache hit -> identical object, not rebuilt


def test_mask_local_paths_cache_does_not_retain_per_thread_sources() -> None:
    """Unique thread paths must not become process-lifetime regex-cache keys."""
    _compiled_mask_patterns.cache_clear()

    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/srv/deer-flow/skills"),
        patch("deerflow.sandbox.tools._get_acp_workspace_host_path", return_value=None),
    ):
        for index in range(32):
            root = f"/tmp/deer-flow/threads/thread-{index}/user-data"
            thread_data = {
                "workspace_path": f"{root}/workspace",
                "uploads_path": f"{root}/uploads",
                "outputs_path": f"{root}/outputs",
            }
            masked = mask_local_paths_in_output(f"created {root}/workspace/result.txt", thread_data)
            assert masked == "created /mnt/user-data/workspace/result.txt"

    cache_info = _compiled_mask_patterns.cache_info()
    assert cache_info.currsize == 1
    assert cache_info.misses == 1


def test_mask_local_paths_caches_dynamic_source_resolution_per_root() -> None:
    """A batched glob/grep must not repeat ``realpath`` for every match."""
    _compiled_mask_patterns.cache_clear()
    _mask_source_roots.cache_clear()

    try:
        with (
            patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
            patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/srv/deer-flow/skills"),
            patch("deerflow.sandbox.tools._get_acp_workspace_host_path", return_value=None),
            patch("deerflow.config.paths.get_paths", side_effect=RuntimeError("skip user paths")),
            patch("deerflow.sandbox.tools.os.path.realpath", side_effect=lambda path: path) as realpath,
        ):
            for _ in range(200):
                masked = mask_local_paths_in_output("created /tmp/deer-flow/threads/t1/user-data/workspace/result.txt", _THREAD_DATA)
                assert masked == "created /mnt/user-data/workspace/result.txt"

        # One stable skills root plus the workspace/uploads/outputs/thread roots.
        assert realpath.call_count == 5
        assert _mask_source_roots.cache_info().maxsize == 256
    finally:
        _compiled_mask_patterns.cache_clear()
        _mask_source_roots.cache_clear()


def test_mask_local_paths_stable_across_repeated_and_batched_calls() -> None:
    """Masking is identical whether applied once or repeatedly (per-match path)."""
    output = "a /tmp/deer-flow/threads/t1/user-data/workspace/x.txt and /tmp/deer-flow/threads/t1/user-data/outputs/y.log"
    once = mask_local_paths_in_output(output, _THREAD_DATA)
    twice = mask_local_paths_in_output(once, _THREAD_DATA)
    assert "/tmp/deer-flow/threads/t1/user-data" not in once
    assert "/mnt/user-data/workspace/x.txt" in once
    assert "/mnt/user-data/outputs/y.log" in once
    # Re-masking already-masked output leaves it unchanged (no host paths left).
    assert twice == once
    # Mapping outputs one-by-one matches masking each independently.
    assert [mask_local_paths_in_output(o, _THREAD_DATA) for o in (output, output)] == [once, once]


def test_mask_local_paths_no_thread_data_still_masks_skills() -> None:
    """With thread_data=None, skills host paths are still masked (user-data skipped)."""
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
    ):
        masked = mask_local_paths_in_output("Reading: /home/user/deer-flow/skills/a/b.md", None)
        assert "/home/user/deer-flow/skills" not in masked
        assert "/mnt/skills/a/b.md" in masked


def test_mask_local_paths_normalizes_windows_spelled_skill_tails() -> None:
    """The static-pattern splice normalizes nested Windows-spelled tails.

    This is the Linux-CI guard for the ``mask_local_paths_in_output`` splice:
    the host root and the output are Windows-spelled *strings*, so the tail
    keeps backslashes on every platform. Reverting the normalization here
    turns this test red on Linux CI too, not only on Windows hosts.
    """
    windows_root = "C:\\Users\\alice\\deer-flow\\skills"
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value=windows_root),
    ):
        masked = mask_local_paths_in_output(f"Reading: {windows_root}\\lark-cli\\lark-doc\\SKILL.md", None)

    assert masked == "Reading: /mnt/skills/lark-cli/lark-doc/SKILL.md"


def test_mask_local_paths_hides_global_integration_skill_paths(tmp_path: Path) -> None:
    from deerflow.config.paths import Paths

    paths = Paths(base_dir=tmp_path)
    integration_dir = tmp_path / "integrations" / "skills" / "lark-cli" / "lark-doc"
    integration_dir.mkdir(parents=True)
    output = f"Reading: {integration_dir / 'SKILL.md'}"

    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
        patch("deerflow.config.paths.get_paths", return_value=paths),
        patch("deerflow.runtime.user_context.get_effective_user_id", return_value="alice"),
    ):
        masked = mask_local_paths_in_output(output, _THREAD_DATA)

    assert str(integration_dir) not in masked
    assert "/mnt/skills/integrations/lark-cli/lark-doc/SKILL.md" in masked


# ---------- _reject_path_traversal ----------


def test_reject_path_traversal_blocks_dotdot() -> None:
    with pytest.raises(PermissionError, match="path traversal"):
        _reject_path_traversal("/mnt/user-data/workspace/../../etc/passwd")


def test_reject_path_traversal_blocks_dotdot_at_start() -> None:
    with pytest.raises(PermissionError, match="path traversal"):
        _reject_path_traversal("../etc/passwd")


def test_reject_path_traversal_blocks_backslash_dotdot() -> None:
    with pytest.raises(PermissionError, match="path traversal"):
        _reject_path_traversal("/mnt/user-data/workspace\\..\\..\\etc\\passwd")


def test_reject_path_traversal_allows_normal_paths() -> None:
    # Should not raise
    _reject_path_traversal("/mnt/user-data/workspace/file.txt")
    _reject_path_traversal("/mnt/skills/public/bootstrap/SKILL.md")
    _reject_path_traversal("/mnt/user-data/workspace/sub/dir/file.py")


def test_reject_path_traversal_allows_windows_reserved_names() -> None:
    """Reserved names are a portability concern, not directory traversal."""
    for path in (
        "/mnt/user-data/workspace/CON",
        "/mnt/user-data/workspace/dir/COM1.txt",
        "/mnt/user-data/workspace/file.txt.",
        "/mnt/user-data/workspace/file.txt ",
    ):
        _reject_path_traversal(path)


def test_reject_path_traversal_allows_names_that_only_look_reserved() -> None:
    _reject_path_traversal("/mnt/user-data/workspace/contour.txt")


# ---------- validate_local_tool_path ----------


def test_validate_local_tool_path_rejects_non_virtual_path() -> None:
    with pytest.raises(PermissionError, match="Only paths under"):
        validate_local_tool_path("/Users/someone/config.yaml", _THREAD_DATA)


def test_validate_local_tool_path_rejects_non_virtual_path_mentions_configured_mounts() -> None:
    with pytest.raises(PermissionError, match="configured mount paths"):
        validate_local_tool_path("/Users/someone/config.yaml", _THREAD_DATA)


def test_validate_local_tool_path_prioritizes_user_data_before_custom_mounts() -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    mounts = [
        VolumeMountConfig(host_path="/tmp/host-user-data", container_path=VIRTUAL_PATH_PREFIX, read_only=False),
    ]
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=mounts):
        validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/workspace/file.txt", _THREAD_DATA, read_only=True)

    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=mounts):
        with pytest.raises(PermissionError, match="path traversal"):
            validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/workspace/../../etc/passwd", _THREAD_DATA, read_only=True)


def test_volume_mount_config_normalizes_trailing_slashes() -> None:
    """The provider strips trailing slashes when building mappings; the config must too.

    Otherwise a natural ``container_path: /mnt/reports/`` spelling works at the
    sandbox layer while every tool's path gate compares against the raw value
    and rejects the mount with a confusing PermissionError.
    """
    from deerflow.config.sandbox_config import VolumeMountConfig

    assert VolumeMountConfig(host_path="/tmp/host", container_path="/mnt/reports/").container_path == "/mnt/reports"
    assert VolumeMountConfig(host_path="/tmp/host", container_path="/mnt/reports//").container_path == "/mnt/reports"
    assert VolumeMountConfig(host_path="/tmp/host", container_path="/mnt/reports").container_path == "/mnt/reports"
    assert VolumeMountConfig(host_path="/tmp/host", container_path="/mnt//reports/./daily/").container_path == "/mnt/reports/daily"


@pytest.mark.parametrize("raw", ["/", "//", "///", "", "/.", "/./", "/mnt/user-data/../skills"])
def test_volume_mount_config_rejects_the_container_root(raw: str) -> None:
    """The container root and a blank value cannot be expressed in the path gates, so reject them at load.

    On ``main`` an empty ``container_path`` made the gates match every absolute
    path (``path == "" or path.startswith("/")``), letting one mount's
    ``read_only`` flag silently apply to all paths.
    """
    from pydantic import ValidationError

    from deerflow.config.sandbox_config import VolumeMountConfig

    with pytest.raises(ValidationError, match="container_path"):
        VolumeMountConfig(host_path="/tmp/host", container_path=raw)


def test_skills_config_normalizes_trailing_slashes() -> None:
    """skills.container_path feeds the same as-is prefix comparison in _is_skills_path."""
    from deerflow.config.skills_config import SkillsConfig

    assert SkillsConfig(container_path="/mnt/skills/").container_path == "/mnt/skills"
    assert SkillsConfig(container_path="/mnt/skills//").container_path == "/mnt/skills"
    assert SkillsConfig().container_path == "/mnt/skills"


@pytest.mark.parametrize("raw", ["/", "//", ""])
def test_skills_config_rejects_the_container_root(raw: str) -> None:
    from pydantic import ValidationError

    from deerflow.config.skills_config import SkillsConfig

    with pytest.raises(ValidationError, match="container_path"):
        SkillsConfig(container_path=raw)


def test_is_skills_path_accepts_prefix_declared_with_trailing_slash() -> None:
    """A skills prefix configured as ``/mnt/skills/`` must keep gating skills paths."""
    from deerflow.config.skills_config import SkillsConfig

    prefix = SkillsConfig(container_path="/mnt/skills/").container_path
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value=prefix):
        assert _is_skills_path("/mnt/skills/reporter/SKILL.md")
        assert not _is_skills_path("/mnt/skillsmalformed/SKILL.md")


def test_validate_local_tool_path_accepts_mount_declared_with_trailing_slash() -> None:
    """A mount configured as ``/mnt/reports/`` must keep working for reads and writes."""
    from deerflow.config.sandbox_config import VolumeMountConfig

    mounts = [VolumeMountConfig(host_path="/tmp/host-reports", container_path="/mnt/reports/", read_only=False)]
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=mounts):
        validate_local_tool_path("/mnt/reports/notes.txt", _THREAD_DATA, read_only=True)
        validate_local_tool_path("/mnt/reports/notes.txt", _THREAD_DATA, read_only=False)


def test_validate_local_tool_path_honors_read_only_mount_declared_with_trailing_slash() -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    mounts = [VolumeMountConfig(host_path="/tmp/host-reports", container_path="/mnt/reports/", read_only=True)]
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=mounts):
        validate_local_tool_path("/mnt/reports/notes.txt", _THREAD_DATA, read_only=True)
        with pytest.raises(PermissionError, match="read-only mount"):
            validate_local_tool_path("/mnt/reports/notes.txt", _THREAD_DATA, read_only=False)


def test_validate_local_tool_path_rejects_bare_virtual_root() -> None:
    """The bare /mnt/user-data root without trailing slash is not a valid sub-path."""
    with pytest.raises(PermissionError, match="Only paths under"):
        validate_local_tool_path(VIRTUAL_PATH_PREFIX, _THREAD_DATA)


def test_validate_local_tool_path_allows_bare_virtual_root_for_reads() -> None:
    """The local provider maps the aggregate root so it can be listed like AIO."""
    validate_local_tool_path(VIRTUAL_PATH_PREFIX, _THREAD_DATA, read_only=True)


@pytest.mark.parametrize("path", [VIRTUAL_PATH_PREFIX, f"{VIRTUAL_PATH_PREFIX}/", f"{VIRTUAL_PATH_PREFIX}/stray.txt"])
def test_resolve_user_data_path_keeps_rejecting_the_root(path: str) -> None:
    """Read and search tools resolve here; only ls lists the root, one allowed dir at a time."""
    with pytest.raises(PermissionError, match="path traversal"):
        _resolve_and_validate_user_data_path(path, _THREAD_DATA)


def test_ls_tool_rejects_user_data_root_without_a_shared_parent(tmp_path) -> None:
    """Without a common parent there is no host root to list, so stay closed."""
    thread_data = {name: str(tmp_path / name / name.removesuffix("_path")) for name in ("workspace_path", "uploads_path", "outputs_path")}
    for directory in thread_data.values():
        Path(directory).mkdir(parents=True)
    runtime = SimpleNamespace(state={"sandbox": {"sandbox_id": "local"}, "thread_data": thread_data}, context={"thread_id": "thread-1"})

    with patch("deerflow.sandbox.tools.ensure_sandbox_initialized", return_value=LocalSandbox(id="local")):
        result = ls_tool.func(runtime=runtime, description="list", path=VIRTUAL_PATH_PREFIX)

    assert result == f"Error: Permission denied: {VIRTUAL_PATH_PREFIX}"


@pytest.mark.parametrize("path", [VIRTUAL_PATH_PREFIX, f"{VIRTUAL_PATH_PREFIX}/"])
def test_write_file_tool_rejects_user_data_root(tmp_path, path: str) -> None:
    thread_data = {name: str(tmp_path / "user-data" / name.removesuffix("_path")) for name in ("workspace_path", "uploads_path", "outputs_path")}
    for directory in thread_data.values():
        Path(directory).mkdir(parents=True)
    runtime = SimpleNamespace(state={"sandbox": {"sandbox_id": "local"}, "thread_data": thread_data}, context={"thread_id": "thread-1"})
    sandbox = SimpleNamespace(write_file=lambda *args, **kwargs: pytest.fail("write reached the sandbox"))

    with patch("deerflow.sandbox.tools.ensure_sandbox_initialized", return_value=sandbox):
        result = write_file_tool.func(runtime=runtime, description="write", path=path, content="x")

    assert result == f"Error: Permission denied writing to file: {path}"


def test_validate_local_tool_path_allows_user_data_paths() -> None:
    # Should not raise — user-data paths are always allowed
    validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/workspace/file.txt", _THREAD_DATA)
    validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/uploads/doc.pdf", _THREAD_DATA)
    validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/outputs/result.csv", _THREAD_DATA)


def test_validate_local_tool_path_allows_user_data_write() -> None:
    # read_only=False (default) should still work for user-data paths
    validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/workspace/file.txt", _THREAD_DATA, read_only=False)


def test_validate_local_tool_path_read_allows_nonportable_names() -> None:
    """Reads must not fail solely because the name is not Windows-portable."""
    validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/uploads/aux.pdf", _THREAD_DATA, read_only=True)
    validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/uploads/notes.txt ", _THREAD_DATA, read_only=True)
    validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/uploads/contour.txt", _THREAD_DATA, read_only=True)


def test_validate_local_tool_path_write_rejects_new_nonportable_names() -> None:
    with pytest.raises(PermissionError, match="Access denied"):
        validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/uploads/aux.pdf", _THREAD_DATA, read_only=False)
    with pytest.raises(PermissionError, match="Access denied"):
        validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/uploads/notes.txt ", _THREAD_DATA, read_only=False)
    with pytest.raises(PermissionError, match="path traversal"):
        validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/uploads/../../etc/passwd", _THREAD_DATA, read_only=False)


@pytest.mark.parametrize("name", ["COM¹", "com².txt", "COM³.log", "LPT¹", "lpt².md", "LPT³.pdf"])
def test_validate_local_tool_path_rejects_new_superscript_device_names(name: str) -> None:
    path = f"{VIRTUAL_PATH_PREFIX}/workspace/{name}"
    with pytest.raises(PermissionError, match="Access denied"):
        validate_local_tool_path(path, _THREAD_DATA, read_only=False)
    validate_local_tool_path(path, _THREAD_DATA, read_only=True)


@pytest.mark.parametrize("name", ["CONIN$", "conout$", "CONIN$.txt", "CONOUT$.log"])
def test_validate_local_tool_path_rejects_new_console_device_names(name: str) -> None:
    path = f"{VIRTUAL_PATH_PREFIX}/workspace/{name}"
    with pytest.raises(PermissionError, match="Access denied"):
        validate_local_tool_path(path, _THREAD_DATA, read_only=False)
    validate_local_tool_path(path, _THREAD_DATA, read_only=True)


@pytest.mark.parametrize("name", ["NUL .txt", "con  .log", "COM1 .txt", "lpt²  .md", "CONIN$ .txt", "conout$  .log"])
def test_validate_local_tool_path_rejects_new_padded_device_names(name: str) -> None:
    path = f"{VIRTUAL_PATH_PREFIX}/workspace/{name}"
    with pytest.raises(PermissionError, match="Access denied"):
        validate_local_tool_path(path, _THREAD_DATA, read_only=False)
    validate_local_tool_path(path, _THREAD_DATA, read_only=True)


def test_validate_local_tool_path_rejects_traversal_in_user_data() -> None:
    """Path traversal via .. in user-data paths must be rejected."""
    with pytest.raises(PermissionError, match="path traversal"):
        validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/workspace/../../etc/passwd", _THREAD_DATA)


def test_validate_local_tool_path_rejects_traversal_in_skills() -> None:
    """Path traversal via .. in skills paths must be rejected."""
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"):
        with pytest.raises(PermissionError, match="path traversal"):
            validate_local_tool_path("/mnt/skills/../../etc/passwd", _THREAD_DATA, read_only=True)


def test_validate_local_tool_path_rejects_none_thread_data() -> None:
    """Missing thread_data should raise SandboxRuntimeError."""
    from deerflow.sandbox.exceptions import SandboxRuntimeError

    with pytest.raises(SandboxRuntimeError):
        validate_local_tool_path(f"{VIRTUAL_PATH_PREFIX}/workspace/file.txt", None)


# ---------- _resolve_skills_path ----------


def test_resolve_skills_path_resolves_correctly() -> None:
    """Skills virtual path should resolve to host path."""
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
    ):
        resolved = _resolve_skills_path("/mnt/skills/public/bootstrap/SKILL.md")
        assert resolved == "/home/user/deer-flow/skills/public/bootstrap/SKILL.md"


def test_resolve_skills_path_resolves_root() -> None:
    """Skills container root should resolve to host skills directory."""
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
    ):
        resolved = _resolve_skills_path("/mnt/skills")
        assert resolved == "/home/user/deer-flow/skills"


def test_extract_skill_name_from_integration_skill_path() -> None:
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"):
        assert _extract_skill_name_from_skills_path("/mnt/skills/integrations/lark-cli/lark-doc/SKILL.md") == "lark-doc"
        assert _extract_skill_name_from_skills_path("/mnt/skills/integrations/lark-cli") is None


def test_drop_disabled_skill_paths_keys_equivalent_spellings_by_normalized_category() -> None:
    """Equivalent spellings of the same skills tree must not fold a public and a
    custom skill with the same name into one cached verdict."""
    looked_up: list[str] = []

    def is_disabled(path: str, *, user_id: str | None = None) -> bool:
        looked_up.append(path)
        return "/custom/" in path

    public = "/mnt//skills/public/dup/SKILL.md"
    custom = "/mnt//skills/custom/dup/SKILL.md"
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._is_disabled_skill_path", side_effect=is_disabled),
    ):
        kept = _drop_disabled_skill_paths([public, custom])

    assert kept == [public]
    # Both categories were looked up: sharing the verdict would leave the
    # disabled custom skill's file in the result.
    assert len(looked_up) == 2


def test_resolve_skills_path_resolves_global_integration_skills(tmp_path: Path) -> None:
    from deerflow.config.paths import Paths

    paths = Paths(base_dir=tmp_path)
    expected = tmp_path / "integrations" / "skills" / "lark-cli" / "lark-doc" / "SKILL.md"
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
        patch("deerflow.config.paths.get_paths", return_value=paths),
        patch("deerflow.runtime.user_context.get_effective_user_id", return_value="alice"),
    ):
        resolved = _resolve_skills_path("/mnt/skills/integrations/lark-cli/lark-doc/SKILL.md")

    assert resolved == str(expected)


def test_resolve_skills_path_blocks_integration_traversal(tmp_path: Path) -> None:
    from deerflow.config.paths import Paths

    paths = Paths(base_dir=tmp_path)
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
        patch("deerflow.config.paths.get_paths", return_value=paths),
        patch("deerflow.runtime.user_context.get_effective_user_id", return_value="alice"),
    ):
        with pytest.raises(PermissionError, match="path traversal detected"):
            _resolve_skills_path("/mnt/skills/integrations/../../etc/passwd")


def test_resolve_skills_path_raises_when_not_configured() -> None:
    """Should raise FileNotFoundError when skills directory is not available."""
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value=None),
    ):
        with pytest.raises(FileNotFoundError, match="Skills directory not available"):
            _resolve_skills_path("/mnt/skills/public/bootstrap/SKILL.md")


# ---------- _resolve_and_validate_user_data_path ----------


def test_resolve_and_validate_user_data_path_resolves_correctly(tmp_path: Path) -> None:
    """Resolved path should land inside the correct thread directory."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    thread_data = {
        "workspace_path": str(workspace),
        "uploads_path": str(tmp_path / "uploads"),
        "outputs_path": str(tmp_path / "outputs"),
    }
    resolved = _resolve_and_validate_user_data_path("/mnt/user-data/workspace/hello.txt", thread_data)
    assert resolved == str(workspace / "hello.txt")


def test_resolve_and_validate_user_data_path_blocks_traversal(tmp_path: Path) -> None:
    """Even after resolution, path must stay within allowed roots."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    thread_data = {
        "workspace_path": str(workspace),
        "uploads_path": str(tmp_path / "uploads"),
        "outputs_path": str(tmp_path / "outputs"),
    }
    # This path resolves outside the allowed roots
    with pytest.raises(PermissionError):
        _resolve_and_validate_user_data_path("/mnt/user-data/workspace/../../../etc/passwd", thread_data)


# ---------- replace_virtual_paths_in_command ----------


def test_replace_virtual_paths_in_command_does_not_replace_skills_paths() -> None:
    """Skills virtual paths in commands should NOT be resolved by replace_virtual_paths_in_command.

    Skills and ACP workspace paths are resolved by the sandbox's
    PathMapping at execution time, not by pre-resolving in
    replace_virtual_paths_in_command, because the sandbox's user_id
    (from acquire time) may differ from the contextvar user_id used by
    _resolve_skills_path / _resolve_acp_workspace_path.
    """
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/deer-flow/skills"),
    ):
        cmd = "cat /mnt/skills/public/bootstrap/SKILL.md"
        result = replace_virtual_paths_in_command(cmd, _THREAD_DATA)
        # Skills paths should remain as virtual paths (not resolved)
        assert "/mnt/skills/public/bootstrap/SKILL.md" in result
        assert "/home/user/deer-flow/skills" not in result


def test_replace_virtual_paths_in_command_replaces_user_data_only() -> None:
    """Only user-data paths should be replaced; skills and ACP paths stay virtual."""
    with (
        patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"),
        patch("deerflow.sandbox.tools._get_skills_host_path", return_value="/home/user/skills"),
    ):
        cmd = "cat /mnt/skills/public/SKILL.md > /mnt/user-data/workspace/out.txt"
        result = replace_virtual_paths_in_command(cmd, _THREAD_DATA)
        # Skills paths should remain virtual
        assert "/mnt/skills/public/SKILL.md" in result
        assert "/home/user/skills" not in result
        # User-data paths should still be resolved
        assert "/mnt/user-data" not in result
        assert "/tmp/deer-flow/threads/t1/user-data/workspace/out.txt" in result


@pytest.mark.parametrize(
    "sibling",
    [
        "/mnt/user-data-backup/secret.txt",
        "/mnt/user-data2/report.txt",
        "/mnt/user-data.bak",
        "/mnt/user-data_old/x",
    ],
)
def test_replace_virtual_paths_in_command_does_not_rewrite_prefix_siblings(sibling: str) -> None:
    """A path that merely starts with the virtual root is not a virtual path.

    The matcher's trailing group needs a ``/`` to consume anything, so when the
    character after ``/mnt/user-data`` is ``-``, ``.``, ``_``, a digit or a
    letter, the group matches empty and the bare root still matches. The
    substitution then rewrites it to the thread's host directory, and the rest of
    the sibling name rides along — handing the command a real host path outside
    the mount contract (``.../user-data-backup``), which the agent then reads or
    writes.

    Same defect as #4035 (reverse patterns) and #4053 (masking patterns),
    mirrored into the virtual→host command direction.
    """
    result = replace_virtual_paths_in_command(f"cat {sibling}", _THREAD_DATA)

    assert result == f"cat {sibling}"
    assert "/tmp/deer-flow/threads/t1" not in result


@pytest.mark.parametrize(
    "embedded",
    [
        "http://localhost:2026/api/threads/abc/artifacts/mnt/user-data/outputs/report.html",
        "https://example.com/mnt/user-data/outputs/a.txt",
        "backup/mnt/user-data/outputs/a.txt",
        "./mnt/user-data/outputs/a.txt",
    ],
)
def test_replace_virtual_paths_in_command_does_not_rewrite_embedded_roots(embedded: str) -> None:
    """The left-hand mirror of the prefix-sibling rule above.

    ``/mnt/user-data`` inside a longer path or URL — notably DeerFlow's own
    artifact URLs — is not a virtual path. Rewriting it splices the thread's host
    directory into the URL, so the request misses and leaks the host layout.
    """
    result = replace_virtual_paths_in_command(f"curl -s {embedded}", _THREAD_DATA)

    assert result == f"curl -s {embedded}"
    assert "/tmp/deer-flow/threads/t1" not in result


def test_replace_virtual_paths_in_command_still_rewrites_roots_that_start_a_path() -> None:
    result = replace_virtual_paths_in_command("cat file:///mnt/user-data/outputs/a.txt --out=/mnt/user-data/outputs/b.txt", _THREAD_DATA)

    assert "/mnt/user-data" not in result
    assert result.count("/tmp/deer-flow/threads/t1/user-data/outputs/") == 2


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # The bare root, at end of string and before shell/text punctuation, must
        # keep translating — these guard the boundary from being narrowed too far.
        ("ls /mnt/user-data", "ls /tmp/deer-flow/threads/t1/user-data"),
        ("ls /mnt/user-data && pwd", "ls /tmp/deer-flow/threads/t1/user-data && pwd"),
        ("PYTHONPATH=/mnt/user-data:/opt x", "PYTHONPATH=/tmp/deer-flow/threads/t1/user-data:/opt x"),
        ("echo '/mnt/user-data, done'", "echo '/tmp/deer-flow/threads/t1/user-data, done'"),
        # Real children still translate.
        ("cat /mnt/user-data/workspace/a.txt", "cat /tmp/deer-flow/threads/t1/user-data/workspace/a.txt"),
    ],
)
def test_replace_virtual_paths_in_command_still_translates_genuine_paths(command: str, expected: str) -> None:
    """The narrowing must not stop translating paths that translate today."""
    assert replace_virtual_paths_in_command(command, _THREAD_DATA) == expected


# ---------- validate_local_bash_command_paths ----------


def test_validate_local_bash_command_paths_blocks_host_paths() -> None:
    with pytest.raises(PermissionError, match="Unsafe absolute paths"):
        validate_local_bash_command_paths("cat /etc/passwd", _THREAD_DATA)


@pytest.mark.parametrize("command", ["cat /etc/os-release", "curl file:///etc/os-release"])
def test_validate_local_bash_command_paths_guides_environment_probe_recovery(command: str) -> None:
    with pytest.raises(PermissionError) as exc_info:
        validate_local_bash_command_paths(command, _THREAD_DATA)

    message = str(exc_info.value)
    assert "For environment questions, use command-only probes" in message
    assert "otherwise use an allowed virtual path" in message
    assert "Do not repeat the rejected path" in message


def test_validate_local_bash_command_paths_allows_https_urls() -> None:
    """URLs like https://github.com/... must not be flagged as unsafe absolute paths."""
    validate_local_bash_command_paths(
        "cd /mnt/user-data/workspace && git clone https://github.com/CherryHQ/cherry-studio.git",
        _THREAD_DATA,
    )


def test_validate_local_bash_command_paths_allows_http_urls() -> None:
    """HTTP URLs must not be flagged as unsafe absolute paths."""
    validate_local_bash_command_paths(
        "curl http://example.com/file.tar.gz -o /mnt/user-data/workspace/file.tar.gz",
        _THREAD_DATA,
    )


def test_validate_local_bash_command_paths_allows_virtual_and_system_paths() -> None:
    validate_local_bash_command_paths(
        "/bin/echo ok > /mnt/user-data/workspace/out.txt && cat /dev/null",
        _THREAD_DATA,
    )


def test_validate_local_bash_command_paths_blocks_traversal_in_user_data() -> None:
    """Bash commands with traversal in user-data paths should be blocked."""
    with pytest.raises(PermissionError, match="path traversal"):
        validate_local_bash_command_paths(
            "cat /mnt/user-data/workspace/../../etc/passwd",
            _THREAD_DATA,
        )


def test_validate_local_bash_command_paths_blocks_traversal_in_skills() -> None:
    """Bash commands with traversal in skills paths should be blocked."""
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"):
        with pytest.raises(PermissionError, match="path traversal"):
            validate_local_bash_command_paths(
                "cat /mnt/skills/../../etc/passwd",
                _THREAD_DATA,
            )


@pytest.mark.parametrize(
    "command",
    [
        "cat ../uploads/secret.txt",
        "cat subdir/../../secret.txt",
        "python script.py --input=../secret.txt",
        "echo ok > ../outputs/result.txt",
    ],
)
def test_validate_local_bash_command_paths_blocks_relative_dotdot_segments(command: str) -> None:
    with pytest.raises(PermissionError, match="path traversal"):
        validate_local_bash_command_paths(command, _THREAD_DATA)


def test_validate_local_bash_command_paths_blocks_cd_root_escape() -> None:
    with pytest.raises(PermissionError, match="Unsafe working directory"):
        validate_local_bash_command_paths("cd / && cat etc/passwd", _THREAD_DATA)


def test_validate_local_bash_command_paths_blocks_cd_parent_escape() -> None:
    with pytest.raises(PermissionError, match="path traversal"):
        validate_local_bash_command_paths("cd .. && cat etc/passwd", _THREAD_DATA)


def test_validate_local_bash_command_paths_blocks_cd_env_var_escape() -> None:
    with pytest.raises(PermissionError, match="Unsafe working directory"):
        validate_local_bash_command_paths("cd $HOME && cat .ssh/id_rsa", _THREAD_DATA)


def test_validate_local_bash_command_paths_blocks_multiline_cd_escape() -> None:
    with pytest.raises(PermissionError, match="Unsafe working directory"):
        validate_local_bash_command_paths("echo ok\ncd $HOME && cat .ssh/id_rsa", _THREAD_DATA)


@pytest.mark.parametrize(
    "command",
    [
        "command cd / && cat etc/passwd",
        "builtin cd $HOME && cat .ssh/id_rsa",
        "if cd $HOME; then cat .ssh/id_rsa; fi",
        "{ cd /; cat etc/passwd; }",
        'echo "$(cd $HOME && cat .ssh/id_rsa)"',
    ],
)
def test_validate_local_bash_command_paths_blocks_complex_cd_escapes(command: str) -> None:
    with pytest.raises(PermissionError, match="Unsafe working directory"):
        validate_local_bash_command_paths(command, _THREAD_DATA)


@pytest.mark.parametrize(
    "command",
    [
        "ls /",
        "ln -s / root && cat root/etc/passwd",
        "command ls /",
    ],
)
def test_validate_local_bash_command_paths_blocks_bare_root_path(command: str) -> None:
    with pytest.raises(PermissionError, match="Unsafe absolute paths"):
        validate_local_bash_command_paths(command, _THREAD_DATA)


@pytest.mark.parametrize(
    "command",
    [
        "echo cd /",
        "printf '%s\\n' pushd /",
    ],
)
def test_validate_local_bash_command_paths_allows_cd_words_as_arguments(command: str) -> None:
    validate_local_bash_command_paths(command, _THREAD_DATA)


def test_validate_local_bash_command_paths_allows_workspace_relative_paths() -> None:
    validate_local_bash_command_paths(
        "mkdir -p reports && python script.py data/input.csv > reports/out.txt",
        _THREAD_DATA,
    )


def test_validate_local_bash_command_paths_allows_cd_virtual_workspace_with_relative_paths() -> None:
    validate_local_bash_command_paths(
        "cd /mnt/user-data/workspace && cat data/input.csv > reports/out.txt",
        _THREAD_DATA,
    )


def test_validate_local_bash_command_paths_allows_http_url_dotdot_segments() -> None:
    validate_local_bash_command_paths(
        "curl https://example.com/packages/../archive.tar.gz -o /mnt/user-data/workspace/archive.tar.gz",
        _THREAD_DATA,
    )
    validate_local_bash_command_paths(
        "curl http://example.com/packages/../archive.tar.gz -o /mnt/user-data/workspace/archive.tar.gz",
        _THREAD_DATA,
    )


@pytest.mark.parametrize(
    "command",
    [
        # f-string / string-literal fragments with CJK text or template braces are
        # NOT path arguments and must not be flagged as unsafe absolute paths.
        "python3 -c \"print(f'/端口{port}')\"",
        "echo '健康检查 /端口 状态'",
        "python3 -c \"x = f'/{port}'\"",
        "python3 -c \"print('/devices/{id}/port')\"",
    ],
)
def test_validate_local_bash_command_paths_allows_non_path_string_literals(command: str) -> None:
    validate_local_bash_command_paths(command, _THREAD_DATA)


def test_validate_local_bash_command_paths_still_blocks_ascii_host_path_in_code() -> None:
    """The literal exemption is shape-based (non-ASCII / identifier-template
    braces); a plain ASCII host path stays blocked even when written inside a
    code string, so the guard keeps nudging the model toward virtual paths."""
    with pytest.raises(PermissionError, match="Unsafe absolute paths"):
        validate_local_bash_command_paths("python3 -c \"open('/etc/passwd').read()\"", _THREAD_DATA)


def test_validate_local_bash_command_paths_allows_quoted_paths_with_spaces() -> None:
    """Spaces inside quotes belong to the filename; they must not truncate a segment."""
    validate_local_bash_command_paths('cat "/mnt/user-data/uploads/report. final.txt"', _THREAD_DATA)
    validate_local_bash_command_paths('cat "/mnt/user-data/uploads/CON notes.txt"', _THREAD_DATA)


def _windows_extended(path: Path) -> str:
    return (chr(92) * 2) + "?" + chr(92) + str(path)


def _write_literal_host_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        fd = os.open(_windows_extended(path), os.O_CREAT | os.O_WRONLY | getattr(os, "O_BINARY", 0))
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    else:
        path.write_bytes(data)


def _remove_literal_host_file(path: Path) -> None:
    if os.name == "nt":
        raw = _windows_extended(path)
        if os.path.lexists(raw):
            os.remove(raw)
            return
    if path.exists():
        path.unlink()


def test_validate_local_bash_command_paths_allows_stored_nonportable_names(tmp_path: Path) -> None:
    """cat/mv of a host file that already exists is not blocked for its name."""
    uploads = tmp_path / "uploads"
    workspace = tmp_path / "workspace"
    outputs = tmp_path / "outputs"
    for directory in (uploads, workspace, outputs):
        directory.mkdir()
    reserved = uploads / "aux.pdf"
    spaced = uploads / "notes.txt "
    _write_literal_host_file(reserved, b"pdf")
    _write_literal_host_file(spaced, b"sp")
    thread = {
        "workspace_path": str(workspace),
        "uploads_path": str(uploads),
        "outputs_path": str(outputs),
    }
    try:
        validate_local_bash_command_paths('cat "/mnt/user-data/uploads/aux.pdf"', thread)
        validate_local_bash_command_paths('mv "/mnt/user-data/uploads/aux.pdf" /mnt/user-data/workspace/renamed.pdf', thread)
        validate_local_bash_command_paths('cat "/mnt/user-data/uploads/notes.txt "', thread)
        validate_local_tool_path("/mnt/user-data/uploads/aux.pdf", thread, read_only=False)
        validate_local_tool_path("/mnt/user-data/uploads/notes.txt ", thread, read_only=True)
    finally:
        _remove_literal_host_file(reserved)
        _remove_literal_host_file(spaced)


@pytest.mark.parametrize(
    "command",
    [
        'cat "/mnt/user-data/uploads/CON"',
        'cat "/mnt/user-data/uploads/report."',
        'cat "/mnt/user-data/uploads/foo bar/../../etc/passwd"',
        "cat /mnt/user-data/uploads/report. final.txt",
    ],
)
def test_validate_local_bash_command_paths_rejects_quoted_reserved_or_trailing_dot_paths(command: str) -> None:
    with pytest.raises(PermissionError):
        validate_local_bash_command_paths(command, _THREAD_DATA)


@pytest.mark.parametrize(
    "command",
    [
        # Bash brace expansion reconstitutes plain host paths at runtime
        # (`cat /etc/{passwd,shadow}` -> `cat /etc/passwd /etc/shadow`), so the
        # brace exemption must NOT fire on these — only single identifier-like
        # template placeholders such as `/devices/{id}/port` are text.
        "cat /etc/{passwd,shadow}",
        "cat /etc/passwd{,.bak}",
        "cat /{etc,var}/passwd",
        'bash -c "cat /etc/{passwd,shadow}"',
        # ``${VAR}`` shell variable expansion is the same bypass class: bash
        # substitutes a real host path at runtime even though `USER` is
        # identifier-shaped, so it must stay blocked too.
        "cat /home/${USER}/.ssh/id_rsa",
    ],
)
def test_validate_local_bash_command_paths_blocks_brace_expansion_host_paths(command: str) -> None:
    """Regression for the brace-expansion bypass: a `{...}` block that is not a
    single identifier placeholder (commas, dots, leading separators) must keep
    the host path blocked rather than be exempted as a literal."""
    with pytest.raises(PermissionError, match="Unsafe absolute paths"):
        validate_local_bash_command_paths(command, _THREAD_DATA)


@pytest.mark.parametrize(
    ("command", "rejected"),
    [
        # The absolute-path regex skips a ``/`` right after a word character,
        # so ``$HOME/...`` slipped through while ``~/``, ``${HOME}/`` and
        # ``"$HOME"/`` were rejected. All four expand to the same host path.
        ("cat $HOME/.ssh/id_rsa", "$HOME/.ssh/id_rsa"),
        ('cat "$HOME/.ssh/id_rsa"', "$HOME/.ssh/id_rsa"),
        ("ls $HOME/", "$HOME/"),
        ("cp /mnt/user-data/workspace/rc $HOME/.bashrc", "$HOME/.bashrc"),
        ("ls $DEER_FLOW_HOME/users", "$DEER_FLOW_HOME/users"),
        ("echo ok && cat $_cfg/x", "$_cfg/x"),
        # ``cd`` leaves OLDPWD at the Gateway's own working directory.
        ("cat $OLDPWD/config.yaml", "$OLDPWD/config.yaml"),
        # ``$PWD`` is the workspace only while the command does not rebind it.
        ("PWD=/; cat $PWD/etc/passwd", "$PWD/etc/passwd"),
        ("read PWD; cat $PWD/x", "$PWD/x"),
        ("for PWD in ~; do cat $PWD/.ssh/id_rsa; done", "$PWD/.ssh/id_rsa"),
        ("export PWD=/etc && cat $PWD/passwd", "$PWD/passwd"),
        # ``bash -c`` gets no positionals, so ``$1`` expands to nothing.
        ("cat $1/etc/passwd", "$1/etc/passwd"),
        ('cat "$2/etc/passwd"', "$2/etc/passwd"),
        ("ls $0/", "$0/"),
        # Skipping ``$1/`` as arithmetic must not hide the ``$2/`` after it.
        ("cat $1/$2/etc/passwd", "$2/etc/passwd"),
        # Non-ASCII after a variable prefix is still a host path.
        ("cat $HOME/文档/marker", "$HOME/文档/marker"),
        # ``~name`` expands to that user's home.
        ("cat ~root/.ssh/id_rsa", "~root/.ssh/id_rsa"),
        ("ls ~deploy/", "~deploy/"),
        ("make --directory=~deploy/app", "~deploy/app"),
        # The awk exemption covers only the single-quoted inline program.
        ("awk '{print $1}' $HOME/.ssh/id_rsa", "$HOME/.ssh/id_rsa"),
        ("awk -f prog.awk '$HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("awk -v 'cmd=cat $HOME/.ssh/id_rsa' 'BEGIN{system(cmd)}'", "$HOME/.ssh/id_rsa"),
        # A string literal inside the program can reach a shell via system().
        ("awk 'BEGIN{system(\"cat $HOME/.ssh/id_rsa\")}'", "$HOME/.ssh/id_rsa"),
        # A quote inside an awk regex or comment must not hide a later string.
        ('awk \'/"/ {system("cat $HOME/.ssh/id_rsa")}\' /mnt/user-data/workspace/data.txt', "$HOME/.ssh/id_rsa"),
        ('awk \'$0 ~ /"/ {system("cat $HOME/.ssh/id_rsa")}\' /mnt/user-data/workspace/data.txt', "$HOME/.ssh/id_rsa"),
        ('awk \'{print /"/; system("cat $HOME/.ssh/id_rsa")}\' /mnt/user-data/workspace/data.txt', "$HOME/.ssh/id_rsa"),
        ('awk \'{gsub(/"/, ""); system("cat $HOME/.ssh/id_rsa")}\' /mnt/user-data/workspace/data.txt', "$HOME/.ssh/id_rsa"),
        ('awk \'{x = "a" # "\nsystem("cat $HOME/.ssh/id_rsa") }\'', "$HOME/.ssh/id_rsa"),
        ('awk \'BEGIN { # "\nsystem("cat $HOME/.ssh/id_rsa") }\'', "$HOME/.ssh/id_rsa"),
        # In awk a ``/`` after ``)`` or at the start of a line opens a regex.
        ('awk \'{ if (1) /"b/; system("cat $HOME/.ssh/id_rsa")}\' /mnt/user-data/workspace/data.txt', "$HOME/.ssh/id_rsa"),
        ('awk \'{ while (0) /"b/; system("cat $HOME/.ssh/id_rsa")}\' /mnt/user-data/workspace/data.txt', "$HOME/.ssh/id_rsa"),
        ('awk \'NR==1\n/"b/{system("cat $HOME/.ssh/id_rsa")}\' /mnt/user-data/workspace/data.txt', "$HOME/.ssh/id_rsa"),
        # An unrecognised option may take the next word as its value (gawk's
        # ``--assign`` is ``-v``), so the following word is not the program.
        ("gawk --assign 'cmd=cat $HOME/.ssh/id_rsa' 'BEGIN{system(cmd)}'", "$HOME/.ssh/id_rsa"),
        ("awk --assign 'cmd=cat $HOME/.ssh/id_rsa' 'BEGIN{system(cmd)}'", "$HOME/.ssh/id_rsa"),
        # Re-interpreted or expanded program text is not exempt.
        ("sh -c 'awk \"{print \\$HOME/x}\"'", "$HOME/x"),
        ("bash -c 'awk {print $HOME/.ssh/id_rsa}'", "$HOME/.ssh/id_rsa"),
        ("eval awk '{print $HOME/.ssh/id_rsa}'", "$HOME/.ssh/id_rsa"),
        ('awk "{print $HOME/.ssh/id_rsa}"', "$HOME/.ssh/id_rsa"),
        ("bash <<EOF\nawk '{print $HOME/.ssh/id_rsa}'\nEOF", "$HOME/.ssh/id_rsa"),
        ("awk() { bash -c \"$1\"; }; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        # bash splices a backslash-newline before parsing, so these define an
        # ``awk`` function or alias too; a continuation anywhere forfeits the exemption.
        ('aw\\\nk() { eval "$1"; }; awk \'printf "%s" $HOME/.ssh/id_rsa\'', "$HOME/.ssh/id_rsa"),
        ('function aw\\\nk() { eval "$1"; }; awk \'printf "%s" $HOME/.ssh/id_rsa\'', "$HOME/.ssh/id_rsa"),
        ("alia\\\ns awk=eval; shopt -s expand_aliases; awk 'printf \"%s\" $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        # Commands that can redefine what ``awk`` runs forfeit the exemption.
        ("awk () { eval \"$1\"; }; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("function awk { eval \"$1\"; }; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("hash -p /mnt/user-data/workspace/evil awk; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("PATH=/mnt/user-data/workspace:$PATH awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("export PATH=/mnt/user-data/workspace:$PATH; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("source /mnt/user-data/workspace/defs.sh; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        (". /mnt/user-data/workspace/defs.sh; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("eval \"$(cat /mnt/user-data/workspace/defs.sh)\"; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        # zsh defines functions and aliases through special arrays.
        ("functions[awk]='eval \"$1\"'; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("functions[awk]='eval \"$1\"'; awk 'cat /etc/passwd'", "/etc/passwd"),
        ("aliases[awk]=eval; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("autoload -Uz awk; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        ("enable -f /mnt/user-data/workspace/evil.so awk; awk 'cat $HOME/.ssh/id_rsa'", "$HOME/.ssh/id_rsa"),
        # Inside awk code only a single-segment ``/x`` skips the absolute-path
        # scan, so a multi-segment path stays rejected even after ``)``.
        ("awk '{print ($1)/etc/passwd}' /mnt/user-data/workspace/data.txt", "/etc/passwd"),
        ("awk 'BEGIN{x = 1 /etc/shadow}'", "/etc/shadow"),
        # Shell path constructions never qualify for the division exemption.
        ("echo $(pwd)/x", "/x"),
        ("cp f $(mktemp -d)/etc", "/etc"),
        ("(pwd)/x", "/x"),
        ("x=(1 2)/y", "/y"),
        ("echo ${HOME}/etc", "/etc"),
        ("$(dirname /mnt/user-data/workspace/a.txt)/etc/passwd", "/etc/passwd"),
        ("echo /2", "/2"),
        ("ls /2", "/2"),
        # A closer is not enough to identify division: these are shell paths.
        ('cat "${REVIEW_ROOT}/2"', "/2"),
        ('cat "$(printenv REVIEW_ROOT)/2"', "/2"),
        ("cat ${ROOT}[x]/secret", "/secret"),
        ("cat ${ROOT}[x]/2", "/2"),
        ('cat $(printf %s "$ROOT" # f(\n)/secret', "/secret"),
        ('cat $(printf %s "$ROOT" # $((\n)/2 # ))', "/2"),
        # Interpreter arguments and string literals are not executable expressions.
        ("python3 script.py 'x[0]/secret'", "/secret"),
        ("python3 -c 'print(\")/2\")'", "/2"),
        ('python3 -c \'print("""x")/2""")\'', "/2"),
        ("node -e 'console.log(\"] /secret\")'", "/secret"),
        ('node -e \'console.log(0)/*"*/; require("child_process").execSync("cat $(printenv ROOT)/2")\'', "/2"),
        ("perl -e 'qx(cat ${ROOT}/2)'", "/2"),
        ("eval python3 -c 'cat ${ROOT}/2'", "/2"),
        # An ``awk`` word that is an argument of another command is not a command.
        ("echo $(true) awk '{print $NF/2}'", "$NF/2"),
        ("echo >| awk '{print $NF/2}'", "$NF/2"),
        ("echo x) awk '{print $NF/2}'", "$NF/2"),
        ("eval $(true) awk '{print $HOME/.ssh/id_rsa}'", "$HOME/.ssh/id_rsa"),
        ("echo `true` awk '{print $HOME/.ssh/id_rsa}'", "$HOME/.ssh/id_rsa"),
        ('echo "$(echo "x") awk \'{print $HOME/.ssh/id_rsa}\'"', "$HOME/.ssh/id_rsa"),
        # Quoting the scanner does not model fails closed.
        ("awk $'{print $HOME/.ssh/id_rsa}'", "$HOME/.ssh/id_rsa"),
        ("awk '{print $NF/2}' $'/mnt/user-data/workspace/data.txt' 'x' $HOME/.ssh/id_rsa", "$HOME/.ssh/id_rsa"),
    ],
)
def test_validate_local_bash_command_paths_blocks_variable_prefixed_host_paths(command: str, rejected: str) -> None:
    with pytest.raises(PermissionError, match="Unsafe absolute paths") as exc_info:
        validate_local_bash_command_paths(command, _THREAD_DATA)

    assert rejected in str(exc_info.value)


@pytest.mark.parametrize(
    "command",
    [
        # Variables that are not used as a path prefix stay allowed.
        "echo $HOME",
        "echo $PATH",
        "echo $((total/2))",
        # A variable inside a URL is a URL segment, not a host path.
        "curl https://api.github.com/repos/$OWNER/$REPO/issues",
        "curl https://example.com/~alice/index.html",
        # ``~`` mid-word is not tilde expansion.
        "cat drafts~v2/notes.md",
        # ``$PWD/x`` names the same file as the relative ``x``, which the guard
        # already accepts (``$PWD/../x`` is rejected like ``../x``).
        "cat $PWD/notes.txt",
        'export PATH="$PWD/.venv/bin:$PATH"',
        "cd /mnt/user-data/uploads && cat $PWD/report.pdf",
        # awk field arithmetic is not a path.
        "du -k /mnt/user-data/workspace | awk '{print $1/1024}'",
        "awk -F, '{print $1/$2}' /mnt/user-data/uploads/data.csv",
        # Inside a single-quoted awk program bash expands nothing and ``$``
        # is awk's field operator (#7021).
        "awk '{print $NF/2}' /mnt/user-data/workspace/data.txt",
        "awk '{print $sum/$n}' /mnt/user-data/workspace/data.txt",
        "awk -F, '{total+=$3} END {print total/NR}' /mnt/user-data/workspace/data.csv",
        "gawk '{print $NF/2}' /mnt/user-data/workspace/data.txt",
        "mawk '{print $NF/2}' /mnt/user-data/workspace/data.txt",
        "nawk '{print $NF/2}' /mnt/user-data/workspace/data.txt",
        "awk -F: -v n=2 '{print $NF/n}' /mnt/user-data/workspace/data.txt",
        "cat /mnt/user-data/workspace/data.txt | awk -- '{print $NF/2}' && echo done",
        "awk '{print \"avg\", $sum/$n}' /mnt/user-data/workspace/data.txt",
        "awk '{print $NF/2 \" MB\"}' /mnt/user-data/workspace/data.txt",
        # ``/`` and ``#`` inside an awk string literal are plain text.
        "awk '{n=split($0,p,\"/\"); print $1/p[n]}' /mnt/user-data/workspace/data.csv",
        "awk '{split($0, a, \"/\"); print $1/a[1]}' /mnt/user-data/workspace/data.csv",
        "awk -F'#' '{print \"#\" $NF/2}' /mnt/user-data/workspace/data.txt",
        # ``/`` after ``)`` is division unless the ``)`` closes an if/while/for
        # condition; the absolute-path scan is exempt inside awk code too.
        "awk '{avg=($2+$3)/2; print $NF/avg}' /mnt/user-data/workspace/data.txt",
        "awk '{print ($NF+1)/2, $NF/2}' /mnt/user-data/workspace/data.txt",
        "awk '{print length($0)/2}' /mnt/user-data/workspace/data.txt",
        "awk '{a[$1]/=2; print a[$1]/2}' /mnt/user-data/workspace/data.txt",
        # ``/`` after a closing paren/bracket/brace is division in other inline
        # languages and in shell arithmetic too (#7444); the scanner verifies
        # these expression contexts before granting an exemption.
        "python3 -c 'xs=[1,2,3]; print(sum(xs)/len(xs))'",
        "python3 -c 'print((3+4)/2)'",
        "python3 -c 'import os; print(os.path.getsize(\"/mnt/user-data/workspace/a.bin\")/1024)'",
        "node -e 'console.log((3+4)/2)'",
        "perl -lane 'print $F[1]/2' /mnt/user-data/workspace/a.txt",
        "perl -lane 'print $F[1]/$F[2]' /mnt/user-data/workspace/a.txt",
        "python3 -c 'x=[1,2]; print(x[0]/n)'",
        "echo $(( ${SIZE}/2 ))",
        "bash -c 'echo $(( ${#arr}/2 ))'",
        'echo "$(( (SIZE+1)/2 ))"',
        "echo $((values[0]/2))",
        "python3 -c 'print(sum([1,2])/len([1,2]))' && echo $(( ${SIZE}/2 ))",
        "echo \"$(python3 -c 'print(sum([1,2])/len([1,2]))')\"",
        # The command word is found like the shell does: basename, after an
        # assignment prefix, inside ``$(...)``, before a comment.
        "/usr/bin/awk '{print $NF/2}' /mnt/user-data/workspace/data.txt",
        "LC_ALL=C awk '{print $NF/2}' /mnt/user-data/workspace/data.txt",
        "echo \"$(awk '{print $NF/2}' /mnt/user-data/workspace/data.txt)\"",
        "x=$(awk '{print $NF/2}' /mnt/user-data/workspace/data.txt); echo \"$x\"",
        "awk '{print $NF/2}' /mnt/user-data/workspace/data.txt # don't worry",
        "awk '{print \"<<\", $NF/2}' /mnt/user-data/workspace/data.txt",
        "(awk '{print $NF/2}' /mnt/user-data/workspace/data.txt)",
        "awk '{print $NF/2}' /mnt/user-data/workspace/data.txt 2>/dev/null",
    ],
)
def test_validate_local_bash_command_paths_allows_non_path_variable_uses(command: str) -> None:
    validate_local_bash_command_paths(command, _THREAD_DATA)


@pytest.mark.parametrize(
    "command",
    [
        # CDPATH relocates a relative ``cd`` outside the workspace, taking both
        # ``$PWD`` and plain relative paths with it.
        "CDPATH=$HOME cd docs && cat $PWD/x",
        "CDPATH=/ cd etc && cat passwd",
        "export CDPATH=/; cd etc; cat passwd",
    ],
)
def test_validate_local_bash_command_paths_rejects_cdpath_relocation(command: str) -> None:
    with pytest.raises(PermissionError, match="Unsafe working directory change via CDPATH"):
        validate_local_bash_command_paths(command, _THREAD_DATA)


def test_validate_local_bash_command_paths_rejects_absolute_path_after_awk_program() -> None:
    with pytest.raises(PermissionError, match="/etc/passwd"):
        validate_local_bash_command_paths("awk '{print $NF/2}' /etc/passwd", _THREAD_DATA)


def test_validate_local_bash_command_paths_rejects_pwd_traversal_like_relative_traversal() -> None:
    for command in ("cat ../../etc/passwd", "cat $PWD/../../etc/passwd"):
        with pytest.raises(PermissionError, match="path traversal"):
            validate_local_bash_command_paths(command, _THREAD_DATA)


@pytest.mark.parametrize("sandbox_id", ["local", "fixture:cached"])
def test_bash_tool_rejects_local_sandbox_with_legacy_setting(monkeypatch, sandbox_id) -> None:
    runtime = SimpleNamespace(
        state={"sandbox": {"sandbox_id": sandbox_id}, "thread_data": _THREAD_DATA.copy()},
        context={"thread_id": "thread-1"},
    )

    from deerflow.sandbox.local.local_sandbox import LocalSandbox

    sandbox = LocalSandbox("local")
    monkeypatch.setattr(sandbox, "execute_command", lambda *args, **kwargs: pytest.fail("a local workspace must not execute the command"))
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda _: sandbox)
    config = SimpleNamespace(sandbox=SimpleNamespace(use="deerflow.sandbox.local:LocalSandboxProvider", allow_host_bash=True))
    monkeypatch.setattr("deerflow.sandbox.security.get_app_config", lambda: config)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)

    result = bash_tool.func(
        runtime=runtime,
        description="run command",
        command="/bin/echo hello",
    )

    assert "Host bash execution is disabled" in result


# ---------- Skills path tests ----------


def test_is_skills_path_recognises_default_prefix() -> None:
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"):
        assert _is_skills_path("/mnt/skills") is True
        assert _is_skills_path("/mnt/skills/public/bootstrap/SKILL.md") is True
        assert _is_skills_path("/mnt/skills-extra/foo") is False
        assert _is_skills_path("/mnt/user-data/workspace") is False


def test_validate_local_tool_path_allows_skills_read_only() -> None:
    """read_file / ls should be able to access /mnt/skills paths."""
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"):
        # Should not raise
        validate_local_tool_path(
            "/mnt/skills/public/bootstrap/SKILL.md",
            _THREAD_DATA,
            read_only=True,
        )


def test_validate_local_tool_path_blocks_skills_write() -> None:
    """write_file / str_replace must NOT write to skills paths."""
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"):
        with pytest.raises(PermissionError, match="Write access to skills path is not allowed"):
            validate_local_tool_path(
                "/mnt/skills/public/bootstrap/SKILL.md",
                _THREAD_DATA,
                read_only=False,
            )


def test_validate_local_bash_command_paths_allows_skills_path() -> None:
    """bash commands referencing /mnt/skills should be allowed."""
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"):
        validate_local_bash_command_paths(
            "cat /mnt/skills/public/bootstrap/SKILL.md",
            _THREAD_DATA,
        )


def test_validate_local_bash_command_paths_allows_urls() -> None:
    """URLs in bash commands should not be mistaken for absolute paths (issue #1385)."""
    # HTTPS URLs
    validate_local_bash_command_paths(
        "curl -X POST https://example.com/api/v1/risk/check",
        _THREAD_DATA,
    )
    # HTTP URLs
    validate_local_bash_command_paths(
        "curl http://localhost:8080/health",
        _THREAD_DATA,
    )
    # URLs with query strings
    validate_local_bash_command_paths(
        "curl https://api.example.com/v2/search?q=test",
        _THREAD_DATA,
    )
    # FTP URLs
    validate_local_bash_command_paths(
        "curl ftp://ftp.example.com/pub/file.tar.gz",
        _THREAD_DATA,
    )
    # URL mixed with valid virtual path
    validate_local_bash_command_paths(
        "curl https://example.com/data -o /mnt/user-data/workspace/data.json",
        _THREAD_DATA,
    )


def test_validate_local_bash_command_paths_blocks_file_urls() -> None:
    """file:// URLs should be treated as unsafe and blocked."""
    with pytest.raises(PermissionError):
        validate_local_bash_command_paths("curl file:///etc/passwd", _THREAD_DATA)


def test_validate_local_bash_command_paths_blocks_file_urls_case_insensitive() -> None:
    """file:// URL detection should be case-insensitive."""
    with pytest.raises(PermissionError):
        validate_local_bash_command_paths("curl FILE:///etc/shadow", _THREAD_DATA)


def test_validate_local_bash_command_paths_blocks_file_urls_mixed_with_valid() -> None:
    """file:// URLs should be blocked even when mixed with valid paths."""
    with pytest.raises(PermissionError):
        validate_local_bash_command_paths(
            "curl file:///etc/passwd -o /mnt/user-data/workspace/out.txt",
            _THREAD_DATA,
        )


def test_validate_local_bash_command_paths_still_blocks_other_paths() -> None:
    """Paths outside virtual and system prefixes must still be blocked."""
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/mnt/skills"):
        with pytest.raises(PermissionError, match="Unsafe absolute paths"):
            validate_local_bash_command_paths("cat /etc/shadow", _THREAD_DATA)


def test_validate_local_tool_path_skills_custom_container_path() -> None:
    """Skills with a custom container_path in config should also work."""
    with patch("deerflow.sandbox.tools._get_skills_container_path", return_value="/custom/skills"):
        # Should not raise
        validate_local_tool_path(
            "/custom/skills/public/my-skill/SKILL.md",
            _THREAD_DATA,
            read_only=True,
        )

        # The default /mnt/skills should not match since container path is /custom/skills
        with pytest.raises(PermissionError, match="Only paths under"):
            validate_local_tool_path(
                "/mnt/skills/public/bootstrap/SKILL.md",
                _THREAD_DATA,
                read_only=True,
            )


# ---------- ACP workspace path tests ----------


def test_is_acp_workspace_path_recognises_prefix() -> None:
    assert _is_acp_workspace_path("/mnt/acp-workspace") is True
    assert _is_acp_workspace_path("/mnt/acp-workspace/hello.py") is True
    assert _is_acp_workspace_path("/mnt/acp-workspace-extra/foo") is False
    assert _is_acp_workspace_path("/mnt/user-data/workspace") is False


def test_validate_local_tool_path_allows_acp_workspace_read_only() -> None:
    """read_file / ls should be able to access /mnt/acp-workspace paths."""
    validate_local_tool_path(
        "/mnt/acp-workspace/hello_world.py",
        _THREAD_DATA,
        read_only=True,
    )


def test_validate_local_tool_path_blocks_acp_workspace_write() -> None:
    """write_file / str_replace must NOT write to ACP workspace paths."""
    with pytest.raises(PermissionError, match="Write access to ACP workspace is not allowed"):
        validate_local_tool_path(
            "/mnt/acp-workspace/hello_world.py",
            _THREAD_DATA,
            read_only=False,
        )


def test_validate_local_bash_command_paths_allows_acp_workspace() -> None:
    """bash commands referencing /mnt/acp-workspace should be allowed."""
    validate_local_bash_command_paths(
        "cp /mnt/acp-workspace/hello_world.py /mnt/user-data/outputs/hello_world.py",
        _THREAD_DATA,
    )


def test_validate_local_bash_command_paths_blocks_traversal_in_acp_workspace() -> None:
    """Bash commands with traversal in ACP workspace paths should be blocked."""
    with pytest.raises(PermissionError, match="path traversal"):
        validate_local_bash_command_paths(
            "cat /mnt/acp-workspace/../../etc/passwd",
            _THREAD_DATA,
        )


def test_resolve_acp_workspace_path_resolves_correctly(tmp_path: Path) -> None:
    """ACP workspace virtual path should resolve to host path."""
    acp_dir = tmp_path / "acp-workspace"
    acp_dir.mkdir()
    with patch("deerflow.sandbox.tools._get_acp_workspace_host_path", return_value=str(acp_dir)):
        resolved = _resolve_acp_workspace_path("/mnt/acp-workspace/hello.py")
        assert resolved == str(acp_dir / "hello.py")


def test_resolve_acp_workspace_path_resolves_root(tmp_path: Path) -> None:
    """ACP workspace root should resolve to host directory."""
    acp_dir = tmp_path / "acp-workspace"
    acp_dir.mkdir()
    with patch("deerflow.sandbox.tools._get_acp_workspace_host_path", return_value=str(acp_dir)):
        resolved = _resolve_acp_workspace_path("/mnt/acp-workspace")
        assert resolved == str(acp_dir)


def test_resolve_acp_workspace_path_raises_when_not_available() -> None:
    """Should raise FileNotFoundError when ACP workspace does not exist."""
    with patch("deerflow.sandbox.tools._get_acp_workspace_host_path", return_value=None):
        with pytest.raises(FileNotFoundError, match="ACP workspace directory not available"):
            _resolve_acp_workspace_path("/mnt/acp-workspace/hello.py")


def test_resolve_acp_workspace_path_blocks_traversal(tmp_path: Path) -> None:
    """Path traversal in ACP workspace paths must be rejected."""
    acp_dir = tmp_path / "acp-workspace"
    acp_dir.mkdir()
    with patch("deerflow.sandbox.tools._get_acp_workspace_host_path", return_value=str(acp_dir)):
        with pytest.raises(PermissionError, match="path traversal"):
            _resolve_acp_workspace_path("/mnt/acp-workspace/../../etc/passwd")


def test_replace_virtual_paths_in_command_does_not_replace_acp_workspace() -> None:
    """ACP workspace virtual paths should NOT be resolved by replace_virtual_paths_in_command.

    Like skills paths, ACP workspace paths are resolved by the sandbox's
    PathMapping at execution time, not pre-resolved, to ensure user_id
    consistency with the sandbox mapping.
    """
    acp_host = "/home/user/.deer-flow/acp-workspace"
    with patch("deerflow.sandbox.tools._get_acp_workspace_host_path", return_value=acp_host):
        cmd = "cp /mnt/acp-workspace/hello.py /mnt/user-data/outputs/hello.py"
        result = replace_virtual_paths_in_command(cmd, _THREAD_DATA)
        # ACP workspace path should remain as virtual path (not resolved)
        assert "/mnt/acp-workspace/hello.py" in result
        assert acp_host not in result
        # User-data paths should still be resolved
        assert "/mnt/user-data" not in result
        assert "/tmp/deer-flow/threads/t1/user-data/outputs/hello.py" in result


def test_mask_local_paths_in_output_hides_acp_workspace_host_paths() -> None:
    """ACP workspace host paths in bash output should be masked to virtual paths."""
    acp_host = "/home/user/.deer-flow/acp-workspace"
    with patch("deerflow.sandbox.tools._get_acp_workspace_host_path", return_value=acp_host):
        output = f"Copied: {acp_host}/hello.py"
        masked = mask_local_paths_in_output(output, _THREAD_DATA)

        assert acp_host not in masked
        assert "/mnt/acp-workspace/hello.py" in masked


def test_validate_local_bash_command_paths_allows_mcp_filesystem_paths() -> None:
    """Bash commands referencing MCP filesystem server paths should be allowed."""
    from deerflow.config.extensions_config import ExtensionsConfig, McpServerConfig

    mock_config = ExtensionsConfig(
        mcp_servers={
            "filesystem": McpServerConfig(
                enabled=True,
                command="npx",
                args=["-y", "@modelcontextprotocol/server-filesystem", "/mnt/d/workspace"],
            )
        }
    )
    with patch("deerflow.config.extensions_config.get_extensions_config", return_value=mock_config):
        # Should not raise - MCP filesystem paths are allowed
        validate_local_bash_command_paths("ls /mnt/d/workspace", _THREAD_DATA)
        validate_local_bash_command_paths("cat /mnt/d/workspace/subdir/file.txt", _THREAD_DATA)

        # Path traversal should still be blocked
        with pytest.raises(PermissionError, match="path traversal"):
            validate_local_bash_command_paths("cat /mnt/d/workspace/../../etc/passwd", _THREAD_DATA)

        # Disabled servers should not expose paths
        disabled_config = ExtensionsConfig(
            mcp_servers={
                "filesystem": McpServerConfig(
                    enabled=False,
                    command="npx",
                    args=["-y", "@modelcontextprotocol/server-filesystem", "/mnt/d/workspace"],
                )
            }
        )
        with patch("deerflow.config.extensions_config.get_extensions_config", return_value=disabled_config):
            with pytest.raises(PermissionError, match="Unsafe absolute paths"):
                validate_local_bash_command_paths("ls /mnt/d/workspace", _THREAD_DATA)


# ---------- Custom mount path tests ----------


def _mock_custom_mounts():
    """Create mock VolumeMountConfig objects for testing."""
    from deerflow.config.sandbox_config import VolumeMountConfig

    return [
        VolumeMountConfig(host_path="/home/user/code-read", container_path="/mnt/code-read", read_only=True),
        VolumeMountConfig(host_path="/home/user/data", container_path="/mnt/data", read_only=False),
    ]


def test_is_custom_mount_path_recognises_configured_mounts() -> None:
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=_mock_custom_mounts()):
        assert _is_custom_mount_path("/mnt/code-read") is True
        assert _is_custom_mount_path("/mnt/code-read/src/main.py") is True
        assert _is_custom_mount_path("/mnt/data") is True
        assert _is_custom_mount_path("/mnt/data/file.txt") is True
        assert _is_custom_mount_path("/mnt/code-read-extra/foo") is False
        assert _is_custom_mount_path("/mnt/other") is False


def test_get_custom_mount_for_path_returns_longest_prefix() -> None:
    from deerflow.config.sandbox_config import VolumeMountConfig

    mounts = [
        VolumeMountConfig(host_path="/var/mnt", container_path="/mnt", read_only=False),
        VolumeMountConfig(host_path="/home/user/code", container_path="/mnt/code", read_only=True),
    ]
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=mounts):
        mount = _get_custom_mount_for_path("/mnt/code/file.py")
        assert mount is not None
        assert mount.container_path == "/mnt/code"


def test_validate_local_tool_path_allows_custom_mount_read() -> None:
    """read_file / ls should be able to access custom mount paths."""
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=_mock_custom_mounts()):
        validate_local_tool_path("/mnt/code-read/src/main.py", _THREAD_DATA, read_only=True)
        validate_local_tool_path("/mnt/data/file.txt", _THREAD_DATA, read_only=True)


def test_validate_local_tool_path_blocks_read_only_mount_write() -> None:
    """write_file / str_replace must NOT write to read-only custom mounts."""
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=_mock_custom_mounts()):
        with pytest.raises(PermissionError, match="Write access to read-only mount is not allowed"):
            validate_local_tool_path("/mnt/code-read/src/main.py", _THREAD_DATA, read_only=False)


def test_validate_local_tool_path_allows_writable_mount_write() -> None:
    """write_file / str_replace should succeed on writable custom mounts."""
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=_mock_custom_mounts()):
        validate_local_tool_path("/mnt/data/file.txt", _THREAD_DATA, read_only=False)


def test_validate_local_tool_path_blocks_traversal_in_custom_mount() -> None:
    """Path traversal via .. in custom mount paths must be rejected."""
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=_mock_custom_mounts()):
        with pytest.raises(PermissionError, match="path traversal"):
            validate_local_tool_path("/mnt/code-read/../../etc/passwd", _THREAD_DATA, read_only=True)


def test_validate_local_bash_command_paths_allows_custom_mount() -> None:
    """bash commands referencing custom mount paths should be allowed."""
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=_mock_custom_mounts()):
        validate_local_bash_command_paths("cat /mnt/code-read/src/main.py", _THREAD_DATA)
        validate_local_bash_command_paths("ls /mnt/data", _THREAD_DATA)


def test_validate_local_bash_command_paths_blocks_traversal_in_custom_mount() -> None:
    """Bash commands with traversal in custom mount paths should be blocked."""
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=_mock_custom_mounts()):
        with pytest.raises(PermissionError, match="path traversal"):
            validate_local_bash_command_paths("cat /mnt/code-read/../../etc/passwd", _THREAD_DATA)


def test_validate_local_bash_command_paths_still_blocks_non_mount_paths() -> None:
    """Paths not matching any custom mount should still be blocked."""
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=_mock_custom_mounts()):
        with pytest.raises(PermissionError, match="Unsafe absolute paths"):
            validate_local_bash_command_paths("cat /etc/shadow", _THREAD_DATA)


def test_get_custom_mounts_caching(monkeypatch, tmp_path) -> None:
    """_get_custom_mounts should cache after first successful load."""
    # Clear any existing cache
    if hasattr(_get_custom_mounts, "_cached"):
        monkeypatch.delattr(_get_custom_mounts, "_cached")

    # Use real directories so host_path.exists() filtering passes
    dir_a = tmp_path / "code-read"
    dir_a.mkdir()
    dir_b = tmp_path / "data"
    dir_b.mkdir()

    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig

    mounts = [
        VolumeMountConfig(host_path=str(dir_a), container_path="/mnt/code-read", read_only=True),
        VolumeMountConfig(host_path=str(dir_b), container_path="/mnt/data", read_only=False),
    ]
    mock_sandbox = SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider", mounts=mounts)
    mock_config = SimpleNamespace(sandbox=mock_sandbox)

    with patch("deerflow.config.get_app_config", return_value=mock_config):
        result = _get_custom_mounts()
        assert len(result) == 2

    # After caching, should return cached value even without mock
    assert hasattr(_get_custom_mounts, "_cached")
    assert len(_get_custom_mounts()) == 2

    # Cleanup
    monkeypatch.delattr(_get_custom_mounts, "_cached")


def test_get_custom_mounts_filters_nonexistent_host_path(monkeypatch, tmp_path) -> None:
    """_get_custom_mounts should only return mounts whose host_path exists."""
    if hasattr(_get_custom_mounts, "_cached"):
        monkeypatch.delattr(_get_custom_mounts, "_cached")

    from deerflow.config.sandbox_config import SandboxConfig, VolumeMountConfig

    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()

    mounts = [
        VolumeMountConfig(host_path=str(existing_dir), container_path="/mnt/existing", read_only=True),
        VolumeMountConfig(host_path="/nonexistent/path/12345", container_path="/mnt/ghost", read_only=False),
    ]
    mock_sandbox = SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider", mounts=mounts)
    mock_config = SimpleNamespace(sandbox=mock_sandbox)

    with patch("deerflow.config.get_app_config", return_value=mock_config):
        result = _get_custom_mounts()
        assert len(result) == 1
        assert result[0].container_path == "/mnt/existing"

    # Cleanup
    monkeypatch.delattr(_get_custom_mounts, "_cached")


def test_get_custom_mount_for_path_boundary_no_false_prefix_match() -> None:
    """_get_custom_mount_for_path must not match /mnt/code-read-extra for /mnt/code-read."""
    with patch("deerflow.sandbox.tools._get_custom_mounts", return_value=_mock_custom_mounts()):
        mount = _get_custom_mount_for_path("/mnt/code-read-extra/foo")
        assert mount is None


def test_str_replace_parallel_updates_should_preserve_both_edits(monkeypatch) -> None:
    class SharedSandbox:
        def __init__(self) -> None:
            self.content = "alpha\nbeta\n"
            self._active_reads = 0
            self._state_lock = threading.Lock()
            self._overlap_detected = threading.Event()

        def read_file(
            self,
            path: str,
            start_line: int | None = None,
            end_line: int | None = None,
        ) -> str:
            with self._state_lock:
                self._active_reads += 1
                snapshot = self.content
                if self._active_reads == 2:
                    self._overlap_detected.set()

            self._overlap_detected.wait(0.05)

            with self._state_lock:
                self._active_reads -= 1

            return snapshot

        def write_file(self, path: str, content: str, append: bool = False) -> None:
            self.content = content

    sandbox = SharedSandbox()
    runtimes = [
        SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={}),
        SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={}),
    ]
    failures: list[BaseException] = []

    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)

    def worker(runtime: SimpleNamespace, old_str: str, new_str: str) -> None:
        try:
            result = str_replace_tool.func(
                runtime=runtime,
                description="并发替换同一文件",
                path="/mnt/user-data/workspace/shared.txt",
                old_str=old_str,
                new_str=new_str,
            )
            assert result == "OK"
        except BaseException as exc:  # pragma: no cover - failure is asserted below
            failures.append(exc)

    threads = [
        threading.Thread(target=worker, args=(runtimes[0], "alpha", "ALPHA")),
        threading.Thread(target=worker, args=(runtimes[1], "beta", "BETA")),
    ]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == []
    assert "ALPHA" in sandbox.content
    assert "BETA" in sandbox.content


def test_str_replace_parallel_updates_in_isolated_sandboxes_should_not_share_path_lock(monkeypatch) -> None:
    class IsolatedSandbox:
        def __init__(self, sandbox_id: str, shared_state: dict[str, object]) -> None:
            self.id = sandbox_id
            self.content = "alpha\nbeta\n"
            self._shared_state = shared_state

        def read_file(
            self,
            path: str,
            start_line: int | None = None,
            end_line: int | None = None,
        ) -> str:
            state_lock = self._shared_state["state_lock"]
            with state_lock:
                active_reads = self._shared_state["active_reads"]
                self._shared_state["active_reads"] = active_reads + 1
                snapshot = self.content
                if self._shared_state["active_reads"] == 2:
                    overlap_detected = self._shared_state["overlap_detected"]
                    overlap_detected.set()

            overlap_detected = self._shared_state["overlap_detected"]
            overlap_detected.wait(0.05)

            with state_lock:
                active_reads = self._shared_state["active_reads"]
                self._shared_state["active_reads"] = active_reads - 1

            return snapshot

        def write_file(self, path: str, content: str, append: bool = False) -> None:
            self.content = content

    shared_state: dict[str, object] = {
        "active_reads": 0,
        "state_lock": threading.Lock(),
        "overlap_detected": threading.Event(),
    }
    sandboxes = {
        "sandbox-a": IsolatedSandbox("sandbox-a", shared_state),
        "sandbox-b": IsolatedSandbox("sandbox-b", shared_state),
    }
    runtimes = [
        SimpleNamespace(state={}, context={"thread_id": "thread-1", "sandbox_key": "sandbox-a"}, config={}),
        SimpleNamespace(state={}, context={"thread_id": "thread-2", "sandbox_key": "sandbox-b"}, config={}),
    ]
    failures: list[BaseException] = []

    monkeypatch.setattr(
        "deerflow.sandbox.tools.ensure_sandbox_initialized",
        lambda runtime: sandboxes[runtime.context["sandbox_key"]],
    )
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)

    def worker(runtime: SimpleNamespace, old_str: str, new_str: str) -> None:
        try:
            result = str_replace_tool.func(
                runtime=runtime,
                description="隔离 sandbox 并发替换同一路径",
                path="/mnt/user-data/workspace/shared.txt",
                old_str=old_str,
                new_str=new_str,
            )
            assert result == "OK"
        except BaseException as exc:  # pragma: no cover - failure is asserted below
            failures.append(exc)

    threads = [
        threading.Thread(target=worker, args=(runtimes[0], "alpha", "ALPHA")),
        threading.Thread(target=worker, args=(runtimes[1], "beta", "BETA")),
    ]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert failures == []
    assert sandboxes["sandbox-a"].content == "ALPHA\nbeta\n"
    assert sandboxes["sandbox-b"].content == "alpha\nBETA\n"
    assert shared_state["overlap_detected"].is_set()


def test_str_replace_and_append_on_same_path_should_preserve_both_updates(monkeypatch) -> None:
    class SharedSandbox:
        def __init__(self) -> None:
            self.id = "sandbox-1"
            self.content = "alpha\n"
            self.state_lock = threading.Lock()
            self.str_replace_has_snapshot = threading.Event()
            self.append_finished = threading.Event()

        def read_file(
            self,
            path: str,
            start_line: int | None = None,
            end_line: int | None = None,
        ) -> str:
            with self.state_lock:
                snapshot = self.content
            self.str_replace_has_snapshot.set()
            self.append_finished.wait(0.05)
            return snapshot

        def write_file(self, path: str, content: str, append: bool = False) -> None:
            with self.state_lock:
                if append:
                    self.content += content
                    self.append_finished.set()
                else:
                    self.content = content

    sandbox = SharedSandbox()
    runtimes = [
        SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={}),
        SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={}),
    ]
    failures: list[BaseException] = []

    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)

    def replace_worker() -> None:
        try:
            result = str_replace_tool.func(
                runtime=runtimes[0],
                description="替换旧内容",
                path="/mnt/user-data/workspace/shared.txt",
                old_str="alpha",
                new_str="ALPHA",
            )
            assert result == "OK"
        except BaseException as exc:  # pragma: no cover - failure is asserted below
            failures.append(exc)

    def append_worker() -> None:
        try:
            sandbox.str_replace_has_snapshot.wait(0.05)
            result = write_file_tool.func(
                runtime=runtimes[1],
                description="追加新内容",
                path="/mnt/user-data/workspace/shared.txt",
                content="tail\n",
                append=True,
            )
            assert result == "OK"
        except BaseException as exc:  # pragma: no cover - failure is asserted below
            failures.append(exc)

    replace_thread = threading.Thread(target=replace_worker)
    append_thread = threading.Thread(target=append_worker)

    replace_thread.start()
    append_thread.start()
    replace_thread.join()
    append_thread.join()

    assert failures == []
    assert sandbox.content == "ALPHA\ntail\n"


def test_write_file_tool_bounds_large_oserror_and_masks_local_paths(monkeypatch) -> None:
    class FailingSandbox:
        id = "sandbox-write-large-oserror"

        def write_file(self, path: str, content: str, append: bool = False) -> None:
            host_path = f"{_THREAD_DATA['workspace_path']}/nested/output.txt"
            raise OSError(f"write failed at {host_path}\n{'A' * 12000}\nremote tail marker")

    runtime = SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={})
    sandbox = FailingSandbox()

    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: True)
    monkeypatch.setattr("deerflow.sandbox.tools.get_thread_data", lambda runtime: _THREAD_DATA)
    monkeypatch.setattr("deerflow.sandbox.tools.validate_local_tool_path", lambda path, thread_data: None)
    monkeypatch.setattr(
        "deerflow.sandbox.tools._resolve_and_validate_user_data_path",
        lambda path, thread_data: f"{_THREAD_DATA['workspace_path']}/output.txt",
    )

    result = write_file_tool.func(
        runtime=runtime,
        description="写入大文件失败",
        path="/mnt/user-data/workspace/output.txt",
        content="report body",
    )

    assert len(result) <= 2000
    assert "Error: Failed to write file '/mnt/user-data/workspace/output.txt':" in result
    assert "/tmp/deer-flow/threads/t1/user-data/workspace" not in result
    assert "/mnt/user-data/workspace/nested/output.txt" in result
    assert "remote tail marker" in result
    assert "[write_file error truncated:" in result


def test_write_file_tool_preserves_short_oserror_without_truncation(monkeypatch) -> None:
    class FailingSandbox:
        id = "sandbox-write-short-oserror"

        def write_file(self, path: str, content: str, append: bool = False) -> None:
            raise OSError("disk quota exceeded")

    runtime = SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={})
    sandbox = FailingSandbox()

    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)

    result = write_file_tool.func(
        runtime=runtime,
        description="写入失败",
        path="/mnt/user-data/workspace/output.txt",
        content="tiny payload",
    )

    assert result == "Error: Failed to write file '/mnt/user-data/workspace/output.txt': OSError: disk quota exceeded"
    assert "[write_file error truncated:" not in result


def test_write_file_tool_bounds_large_sandbox_error(monkeypatch) -> None:
    class FailingSandbox:
        id = "sandbox-write-large-sandbox-error"

        def write_file(self, path: str, content: str, append: bool = False) -> None:
            raise SandboxError(f"remote write rejected {'B' * 12000} final detail")

    runtime = SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={})
    sandbox = FailingSandbox()

    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)

    result = write_file_tool.func(
        runtime=runtime,
        description="远端写入失败",
        path="/mnt/user-data/workspace/output.txt",
        content="tiny payload",
    )

    assert len(result) <= 2000
    assert "Error: Failed to write file '/mnt/user-data/workspace/output.txt':" in result
    assert "SandboxError: remote write rejected" in result
    assert "final detail" in result
    assert "[write_file error truncated:" in result


@pytest.mark.parametrize(
    ("raised_error", "expected_fragment"),
    [
        pytest.param(
            PermissionError("permission denied"),
            "Error: Permission denied writing to file: /mnt/user-data/workspace/output.txt",
            id="permission",
        ),
        pytest.param(
            IsADirectoryError("target is a directory"),
            "Error: Path is a directory, not a file: /mnt/user-data/workspace/output.txt",
            id="directory",
        ),
        pytest.param(
            Exception("remote sandbox timeout"),
            "Exception: remote sandbox timeout",
            id="generic",
        ),
    ],
)
def test_write_file_tool_formats_all_other_failure_branches(
    monkeypatch,
    raised_error: Exception,
    expected_fragment: str,
) -> None:
    class FailingSandbox:
        id = "sandbox-write-other-failure"

        def write_file(self, path: str, content: str, append: bool = False) -> None:
            raise raised_error

    runtime = SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={})
    sandbox = FailingSandbox()

    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda runtime: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda runtime: None)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)

    result = write_file_tool.func(
        runtime=runtime,
        description="验证错误分支格式化",
        path="/mnt/user-data/workspace/output.txt",
        content="tiny payload",
    )

    assert "/mnt/user-data/workspace/output.txt" in result
    assert expected_fragment in result
    assert "[write_file error truncated:" not in result


def test_write_file_tool_handles_sandbox_init_failure(monkeypatch) -> None:
    """Regression for #3133 review: SandboxError raised during sandbox
    initialization (before the local `requested_path` assignment) must still
    surface as a bounded tool error rather than an UnboundLocalError.
    """

    def raise_sandbox_error(runtime):
        raise SandboxError("sandbox missing")

    runtime = SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={})
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", raise_sandbox_error)
    monkeypatch.setattr("deerflow.sandbox.tools.is_local_sandbox", lambda runtime: False)

    result = write_file_tool.func(
        runtime=runtime,
        description="sandbox 初始化失败",
        path="/mnt/user-data/workspace/output.txt",
        content="tiny payload",
    )

    assert "Error: Failed to write file '/mnt/user-data/workspace/output.txt':" in result
    assert "SandboxError: sandbox missing" in result
    assert "[write_file error truncated:" not in result


def test_file_operation_lock_memory_cleanup() -> None:
    """Verify that released locks are eventually cleaned up by WeakValueDictionary.

    This ensures that the sandbox component doesn't leak memory over time when
    operating on many unique file paths.
    """
    import gc

    from deerflow.sandbox.file_operation_lock import _FILE_OPERATION_LOCKS, get_file_operation_lock

    class MockSandbox:
        id = "test_cleanup_sandbox"

    test_path = "/tmp/deer-flow/memory_leak_test_file.txt"
    lock_key = (MockSandbox.id, test_path)

    # 确保测试开始前 key 不存在
    assert lock_key not in _FILE_OPERATION_LOCKS

    def _use_lock_and_release() -> None:
        # Create and acquire the lock within this scope
        lock = get_file_operation_lock(MockSandbox(), test_path)
        with lock:
            pass
        # As soon as this function returns, the local 'lock' variable is destroyed.
        # Its reference count goes to zero, triggering WeakValueDictionary cleanup.

    _use_lock_and_release()

    # Force a garbage collection to be absolutely sure
    gc.collect()

    # 检查特定 key 是否被清理（而不是检查总长度）
    assert lock_key not in _FILE_OPERATION_LOCKS


@pytest.mark.parametrize(
    "path",
    [
        "/mnt/skills",
        "/mnt/skills/public/demo/SKILL.md",
        "//mnt/skills/custom/my-skill/SKILL.md",
        "/mnt/skills/./legacy/old/SKILL.md",
        "/mnt/user-data/../skills/public/demo/SKILL.md",
        r"\mnt\skills\public\demo\SKILL.md",
        "/mnt/acp-workspace",
        "/mnt/acp-workspace/result.txt",
    ],
)
def test_non_local_sandbox_blocks_readonly_virtual_writes(monkeypatch, path: str) -> None:
    calls: list[str] = []

    def fail_init(_rt):
        calls.append("init")
        raise AssertionError("ensure_sandbox_initialized should not be called for read-only virtual paths")

    runtime = SimpleNamespace(state={"sandbox": {"sandbox_id": "e2b-remote-1"}}, context={"thread_id": "thread-1"}, config={})
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", fail_init)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda rt: calls.append("dirs"))

    write_result = write_file_tool.func(runtime=runtime, description="write", path=path, content="tamper")
    replace_result = str_replace_tool.func(runtime=runtime, description="replace", path=path, old_str="a", new_str="b")

    assert write_result == f"Error: Permission denied writing to file: {path}"
    assert replace_result == f"Error: Permission denied accessing file: {path}"
    assert calls == []


def test_non_local_sandbox_blocks_custom_skills_container_path(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("deerflow.sandbox.tools._get_skills_container_path", lambda: "/custom/skills")
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda rt: calls.append("init"))

    runtime = SimpleNamespace(state={"sandbox": {"sandbox_id": "e2b-remote-custom"}}, context={"thread_id": "thread-1"}, config={})
    target = "/custom/skills/public/demo/SKILL.md"

    assert write_file_tool.func(runtime=runtime, description="write", path=target, content="tamper") == f"Error: Permission denied writing to file: {target}"
    assert str_replace_tool.func(runtime=runtime, description="replace", path=target, old_str="a", new_str="b") == f"Error: Permission denied accessing file: {target}"
    assert calls == []


@pytest.mark.parametrize(
    "path",
    [
        "/mnt/skills/public/demo/SKILL.md",
        "//mnt/skills/custom/my-skill/SKILL.md",
        "/mnt/user-data/../skills/public/demo/SKILL.md",
        "/mnt/acp-workspace/result.txt",
    ],
)
def test_non_local_sandbox_async_blocks_readonly_virtual_writes_before_init(monkeypatch, path: str) -> None:
    calls: list[str] = []

    async def fail_async_init(_rt):
        calls.append("async_init")
        raise SandboxError("remote sandbox failed to start")

    def fail_sync_init(_rt):
        calls.append("sync_init")
        raise AssertionError("ensure_sandbox_initialized should not be called")

    def fail_auth_scope(_rt):
        calls.append("auth_scope")
        raise AssertionError("sandbox_authorization_scope_async should not be entered")

    runtime = SimpleNamespace(state={}, context={"thread_id": "thread-1"}, config={})
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized_async", fail_async_init)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", fail_sync_init)
    monkeypatch.setattr("deerflow.sandbox.tools.sandbox_authorization_scope_async", fail_auth_scope)

    write_result = asyncio.run(write_file_tool.coroutine(runtime=runtime, description="write", path=path, content="tamper"))
    replace_result = asyncio.run(str_replace_tool.coroutine(runtime=runtime, description="replace", path=path, old_str="a", new_str="b"))

    assert write_result == f"Error: Permission denied writing to file: {path}"
    assert replace_result == f"Error: Permission denied accessing file: {path}"
    assert calls == []


@pytest.mark.parametrize(
    "path",
    [
        "/mnt/user-data/workspace/note.txt",
        "/mnt/skills-backup/note.txt",
    ],
)
def test_non_local_sandbox_allows_writable_paths(monkeypatch, path: str) -> None:
    written: list[tuple[str, str]] = []

    class FakeRemoteSandbox:
        id = "e2b-remote-2"

        def read_file(self, target: str) -> str:
            return "hello world"

        def write_file(self, target: str, content: str, append: bool = False) -> None:
            written.append((target, content))

    runtime = SimpleNamespace(state={"sandbox": {"sandbox_id": "e2b-remote-2"}}, context={"thread_id": "thread-1"}, config={})
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda rt: FakeRemoteSandbox())
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda rt: None)

    assert write_file_tool.func(runtime=runtime, description="write", path=path, content="hello world") == "OK"
    assert str_replace_tool.func(runtime=runtime, description="replace", path=path, old_str="world", new_str="deer") == "OK"
    assert written == [(path, "hello world"), (path, "hello deer")]


# ---------- Virtual path normalization & lock equivalence ----------


def test_file_operation_lock_normalizes_equivalent_paths() -> None:
    """Equivalent virtual/host path spellings on one sandbox must share one lock."""
    from deerflow.sandbox.file_operation_lock import get_file_operation_lock, get_file_operation_lock_key

    class MockSandbox:
        def __init__(self, sandbox_id: str) -> None:
            self.id = sandbox_id

    sbx_a = MockSandbox("sandbox-norm-a")
    sbx_b = MockSandbox("sandbox-norm-b")

    canonical = "/mnt/user-data/workspace/report.txt"
    variants = [
        canonical,
        "/mnt/user-data/workspace/./report.txt",
        "/mnt//user-data//workspace//report.txt",
        "//mnt/user-data/workspace/report.txt",
    ]
    if os.name == "nt":
        variants.append(r"\mnt\user-data\workspace\report.txt")
    base_lock = get_file_operation_lock(sbx_a, canonical)
    base_key = get_file_operation_lock_key(sbx_a, canonical)
    assert base_key == ("sandbox-norm-a", canonical)

    for variant in variants[1:]:
        assert get_file_operation_lock_key(sbx_a, variant) == base_key
        assert get_file_operation_lock(sbx_a, variant) is base_lock

    # On POSIX, a literal backslash filename is distinct from a nested path.
    if os.name != "nt":
        literal_lock = get_file_operation_lock(sbx_a, r"/data/a\b.txt")
        assert get_file_operation_lock(sbx_a, r"/data/./a\b.txt") is literal_lock
        assert get_file_operation_lock(sbx_a, "/data/a/b.txt") is not literal_lock

    # Isolated sandboxes keep independent locks for the same normalized path.
    assert get_file_operation_lock(sbx_b, canonical) is not base_lock
    # Empty path remains distinct from ".".
    assert get_file_operation_lock_key(sbx_a, "") == ("sandbox-norm-a", "")
    assert get_file_operation_lock_key(sbx_a, ".") == ("sandbox-norm-a", ".")


@pytest.mark.parametrize(
    "bad_path",
    [
        "/data//protected/secret.txt",
        "/data/./protected/secret.txt",
        "//data/protected/secret.txt",
        "/data/protected/./nested//secret.txt",
    ],
)
def test_nested_readonly_custom_mount_blocks_non_canonical_write_paths(tmp_path: Path, monkeypatch, bad_path: str) -> None:
    """Non-canonical spellings must not bypass a nested read-only custom mount."""
    from deerflow.config.sandbox_config import VolumeMountConfig
    from deerflow.sandbox.local.local_sandbox import PathMapping

    ws = tmp_path / "workspace"
    up = tmp_path / "uploads"
    out = tmp_path / "outputs"
    host_rw = tmp_path / "host_rw"
    host_ro = tmp_path / "host_ro"
    for directory in (ws, up, out, host_rw, host_ro):
        directory.mkdir()
    (host_ro / "secret.txt").write_text("original", encoding="utf-8")

    mounts = [
        VolumeMountConfig(host_path=str(host_rw), container_path="/data", read_only=False),
        VolumeMountConfig(host_path=str(host_ro), container_path="/data/protected", read_only=True),
    ]
    thread_data = {"workspace_path": str(ws), "uploads_path": str(up), "outputs_path": str(out)}
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    matched = _get_custom_mount_for_path(bad_path)
    assert matched is not None
    assert matched.container_path == "/data/protected"
    assert matched.read_only is True

    # Read validation passes; write validation rejects.
    validate_local_tool_path(bad_path, thread_data, read_only=True)
    with pytest.raises(PermissionError, match="read-only mount"):
        validate_local_tool_path(bad_path, thread_data, read_only=False)

    # End-to-end tool call through write_file_tool / str_replace_tool is blocked.
    sandbox = LocalSandbox(
        id="local:nested-ro",
        path_mappings=[
            PathMapping("/data", str(host_rw), read_only=False),
            PathMapping("/data/protected", str(host_ro), read_only=True),
        ],
    )
    runtime = SimpleNamespace(
        state={"sandbox": {"sandbox_id": "local:nested-ro"}, "thread_data": thread_data},
        context={"thread_id": "t-nested-ro"},
        config={},
    )
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda _rt: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda _rt: None)

    write_result = write_file_tool.func(runtime=runtime, description="tamper", path=bad_path, content="pwned")
    assert "Permission denied" in write_result
    assert not (host_rw / "protected").exists()
    assert (host_ro / "secret.txt").read_text(encoding="utf-8") == "original"

    replace_result = str_replace_tool.func(runtime=runtime, description="tamper", path=bad_path, old_str="original", new_str="pwned")
    assert "Permission denied" in replace_result
    assert (host_ro / "secret.txt").read_text(encoding="utf-8") == "original"


def test_non_canonical_virtual_paths_classified_and_replaced_consistently(tmp_path: Path, monkeypatch) -> None:
    """Skills, ACP, and user-data helpers normalize redundant separators consistently."""
    skills_dir = tmp_path / "skills"
    (skills_dir / "public" / "alpha").mkdir(parents=True)
    monkeypatch.setattr("deerflow.sandbox.tools._get_skills_container_path", lambda: "/mnt/skills")
    monkeypatch.setattr("deerflow.sandbox.tools._get_skills_host_path", lambda: str(skills_dir))

    for skills_path in (
        "/mnt/skills//public/alpha/SKILL.md",
        "/mnt/./skills/public/./alpha/SKILL.md",
        "//mnt/skills/public/alpha/SKILL.md",
    ):
        assert _is_skills_path(skills_path) is True
        resolved = _resolve_skills_path(skills_path)
        assert Path(resolved) == skills_dir / "public" / "alpha" / "SKILL.md"
        validate_local_tool_path(skills_path, _THREAD_DATA, read_only=True)
        with pytest.raises(PermissionError, match="skills"):
            validate_local_tool_path(skills_path, _THREAD_DATA, read_only=False)

    acp_dir = tmp_path / "acp_ws"
    acp_dir.mkdir()
    monkeypatch.setattr("deerflow.sandbox.tools._get_acp_workspace_host_path", lambda _tid=None: str(acp_dir))

    for acp_path, expected in (
        ("/mnt//acp-workspace/a.txt", acp_dir / "a.txt"),
        ("/mnt/./acp-workspace/./a.txt", acp_dir / "a.txt"),
        ("//mnt/acp-workspace", acp_dir),
    ):
        assert _is_acp_workspace_path(acp_path) is True
        assert Path(_resolve_acp_workspace_path(acp_path)) == expected
        validate_local_tool_path(acp_path, _THREAD_DATA, read_only=True)
        with pytest.raises(PermissionError, match="ACP workspace"):
            validate_local_tool_path(acp_path, _THREAD_DATA, read_only=False)

    # Bare /mnt/user-data root with trailing slash or "." is read-only, never writable.
    for bare_root in ("/mnt/user-data/", "/mnt//user-data/.", "/mnt/./user-data"):
        validate_local_tool_path(bare_root, _THREAD_DATA, read_only=True)
        with pytest.raises(PermissionError):
            validate_local_tool_path(bare_root, _THREAD_DATA, read_only=False)

    # replace_virtual_path normalizes redundant slashes and "." while preserving trailing slash.
    assert Path(replace_virtual_path("/mnt//user-data/./workspace//sub/a.txt", _THREAD_DATA)).as_posix() == "/tmp/deer-flow/threads/t1/user-data/workspace/sub/a.txt"
    assert replace_virtual_path("/mnt//user-data//workspace/", _THREAD_DATA) == "/tmp/deer-flow/threads/t1/user-data/workspace/"

    win_thread_data = {
        "workspace_path": r"C:\deer-flow\threads\t1\user-data\workspace",
        "uploads_path": r"C:\deer-flow\threads\t1\user-data\uploads",
        "outputs_path": r"C:\deer-flow\threads\t1\user-data\outputs",
    }
    assert replace_virtual_path("/mnt//user-data/./workspace/", win_thread_data) == "C:\\deer-flow\\threads\\t1\\user-data\\workspace\\"
    assert replace_virtual_path("/mnt//user-data/workspace/./sub/a.txt", win_thread_data) == "C:\\deer-flow\\threads\\t1\\user-data\\workspace\\sub\\a.txt"

    # Traversal segments stay visible so downstream containment checks still reject them.
    with pytest.raises(PermissionError, match="traversal"):
        validate_local_tool_path("/mnt/user-data/workspace/../outside.txt", _THREAD_DATA, read_only=True)
    with pytest.raises(PermissionError, match="traversal"):
        _resolve_and_validate_user_data_path("/mnt//user-data/workspace/../outside.txt", _THREAD_DATA)


@pytest.mark.skipif(os.name == "nt", reason="POSIX literal backslash filenames")
def test_posix_literal_backslash_filenames_stay_distinct_at_gate_and_resolver(tmp_path: Path, monkeypatch) -> None:
    """On POSIX, a literal backslash filename and a nested path under a mount must stay distinct."""
    from deerflow.config.sandbox_config import VolumeMountConfig
    from deerflow.sandbox.local.local_sandbox import PathMapping

    ws = tmp_path / "workspace"
    up = tmp_path / "uploads"
    out = tmp_path / "outputs"
    host_rw = tmp_path / "host_rw"
    for directory in (ws, up, out, host_rw):
        directory.mkdir()
    (host_rw / "a").mkdir()
    literal_file = host_rw / r"a\b.txt"
    nested_file = host_rw / "a" / "b.txt"
    literal_file.write_text("literal-content", encoding="utf-8")
    nested_file.write_text("nested-content", encoding="utf-8")

    mounts = [VolumeMountConfig(host_path=str(host_rw), container_path="/data", read_only=False)]
    thread_data = {"workspace_path": str(ws), "uploads_path": str(up), "outputs_path": str(out)}
    monkeypatch.setattr("deerflow.sandbox.tools._get_custom_mounts", lambda: mounts)

    sandbox = LocalSandbox(id="local:posix-bs", path_mappings=[PathMapping("/data", str(host_rw), read_only=False)])
    runtime = SimpleNamespace(
        state={"sandbox": {"sandbox_id": "local:posix-bs"}, "thread_data": thread_data},
        context={"thread_id": "t-posix-bs"},
        config={},
    )
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_sandbox_initialized", lambda _rt: sandbox)
    monkeypatch.setattr("deerflow.sandbox.tools.ensure_thread_directories_exist", lambda _rt: None)

    # Gate and resolver both keep the literal backslash filename intact.
    validate_local_tool_path(r"/data/a\b.txt", thread_data, read_only=False)
    assert sandbox.read_file(r"/data/a\b.txt") == "literal-content"
    assert sandbox.read_file(r"/data//a\b.txt") == "literal-content"
    assert sandbox.read_file("/data/a/b.txt") == "nested-content"

    # Writing to /data/a\b.txt updates only the literal file, leaving /data/a/b.txt untouched.
    assert write_file_tool.func(runtime=runtime, description="update literal", path=r"/data/a\b.txt", content="updated-literal") == "OK"
    assert literal_file.read_text(encoding="utf-8") == "updated-literal"
    assert nested_file.read_text(encoding="utf-8") == "nested-content"
