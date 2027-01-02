"""Enabled-only filesystem projections exposed to sandbox providers."""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from deerflow.config.extensions_config import ExtensionsConfig, SkillStateConfig
from deerflow.config.paths import Paths
from deerflow.sandbox.middleware import SandboxMiddleware
from deerflow.skills import projection
from deerflow.skills.projection import (
    ensure_public_skill_projection,
    ensure_skill_projections,
    ensure_thread_skill_projection,
    rebuild_skill_projections,
    skill_projection_mutation,
)
from deerflow.skills.storage.user_scoped_skill_storage import UserScopedSkillStorage


def _skill_content(name: str, marker: str = "v1") -> str:
    return f"---\nname: {name}\ndescription: {marker}\n---\n\n# {name}\n\n{marker}\n"


def _write_skill(root: Path, name: str, marker: str = "v1") -> Path:
    target = root / name / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_skill_content(name, marker), encoding="utf-8")
    return target


@pytest.fixture
def projection_env(tmp_path: Path):
    skills_root = tmp_path / "skills"
    (skills_root / "public").mkdir(parents=True)
    (skills_root / "custom").mkdir()
    paths = Paths(base_dir=tmp_path)
    config = SimpleNamespace(
        skills=SimpleNamespace(
            get_skills_path=lambda: skills_root,
            container_path="/mnt/skills",
            use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage",
        )
    )
    extensions = ExtensionsConfig()

    with (
        patch("deerflow.config.paths.get_paths", return_value=paths),
        patch("deerflow.config.extensions_config.ExtensionsConfig.from_file", return_value=extensions),
        patch("deerflow.config.extensions_config.get_extensions_config", return_value=extensions),
    ):
        storage = UserScopedSkillStorage("alice", host_path=str(skills_root), app_config=config)
        yield SimpleNamespace(
            root=tmp_path,
            skills_root=skills_root,
            paths=paths,
            config=config,
            extensions=extensions,
            storage=storage,
        )


def test_projection_contains_only_enabled_skills(projection_env) -> None:
    env = projection_env
    enabled = _write_skill(env.skills_root / "public", "enabled-skill")
    _write_skill(env.skills_root / "public", "disabled-skill")
    env.extensions.skills["disabled-skill"] = SkillStateConfig(enabled=False)

    projected = rebuild_skill_projections(env.storage)

    enabled_view = projected.public / "enabled-skill" / "SKILL.md"
    assert enabled_view.read_text(encoding="utf-8") == enabled.read_text(encoding="utf-8")
    assert not (projected.public / "disabled-skill").exists()


def test_projection_rebuild_removes_newly_disabled_skill(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "demo-skill")
    projected = rebuild_skill_projections(env.storage)
    assert (projected.public / "demo-skill" / "SKILL.md").is_file()

    env.extensions.skills["demo-skill"] = SkillStateConfig(enabled=False)
    rebuild_skill_projections(env.storage)

    assert not (projected.public / "demo-skill").exists()


def test_nested_skill_frontmatter_is_supporting_data_inside_parent_package(projection_env) -> None:
    env = projection_env
    parent_root = env.skills_root / "public" / "parent-skill"
    _write_skill(env.skills_root / "public", "parent-skill")
    nested = _write_skill(parent_root / "fixtures", "nested-skill")
    env.extensions.skills["nested-skill"] = SkillStateConfig(enabled=False)

    projected = rebuild_skill_projections(env.storage)
    nested_view = projected.public / nested.parent.relative_to(env.skills_root / "public")

    assert (projected.public / "parent-skill" / "SKILL.md").is_file()
    assert (nested_view / "SKILL.md").is_file()


def test_projection_copies_instead_of_hardlinking_source_files(projection_env) -> None:
    env = projection_env
    source = _write_skill(env.skills_root / "public", "demo-skill")
    projected = rebuild_skill_projections(env.storage)
    target = projected.public / "demo-skill" / "SKILL.md"

    assert target.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")
    assert target.stat().st_ino != source.stat().st_ino

    target.write_text("MUTATED\n", encoding="utf-8")
    assert source.read_text(encoding="utf-8") != "MUTATED\n"


@pytest.mark.skipif(os.name != "nt", reason="native Windows path-length regression")
def test_thread_projection_handles_long_paths(projection_env, monkeypatch) -> None:
    from deerflow.utils.host_paths import extended_length_path

    env = projection_env
    source_root = env.skills_root / "public" / "lesson"
    _write_skill(env.skills_root / "public", "lesson")
    support = Path("scripts", "nested-" + "a" * 40, "outputs-" + "b" * 40, "projected-lesson-output.txt")
    source_support = extended_length_path(source_root / support)
    source_support.parent.mkdir(parents=True, exist_ok=True)
    source_support.write_text("projected through a long thread path\n", encoding="utf-8")

    thread_id = "thread-" + "c" * 57
    probe_root = env.paths.thread_skills_view_dir(thread_id, user_id="u")
    # Ensure the projection lock directory itself exceeds Windows' legacy
    # 248-character CreateDirectory limit when LongPathsEnabled is 0 (#9047).
    projection_user_id = "u" * (1 + max(0, 248 - len(str(probe_root.parent))))
    projection_storage = UserScopedSkillStorage(
        projection_user_id,
        host_path=str(env.skills_root),
        app_config=env.config,
    )
    expected_root = env.paths.thread_skills_view_dir(
        thread_id,
        user_id=projection_user_id,
    )
    lock_path = expected_root.parent / f".{expected_root.name}.projection.lock"
    target = expected_root / "public" / "lesson" / support
    manifest_temp = expected_root / ".projection-manifest-xxxxxxxx.tmp"
    assert len(str(lock_path.parent)) >= 248
    assert len(str(lock_path)) >= 260
    assert len(str(manifest_temp)) >= 260
    assert len(str(target)) >= 300

    real_open = projection.os.open
    real_mkdir = os.mkdir
    real_stat = os.stat
    real_scandir = os.scandir
    real_path_open = Path.open
    real_rmtree = projection.shutil.rmtree
    real_mkstemp = projection.tempfile.mkstemp

    def legacy_path_error(path, *, limit: int = 260, winerror: int = 206) -> OSError | None:
        value = os.fspath(path)
        if str(value).startswith("\\\\?\\"):
            return None
        ordinary = Path(value)
        if len(str(ordinary.absolute())) >= limit and ordinary.is_relative_to(expected_root.parent):
            if winerror == 3:
                error: OSError = FileNotFoundError(2, "The system cannot find the path specified", str(ordinary))
            else:
                error = OSError(206, "The filename or extension is too long")
            error.winerror = winerror
            return error
        return None

    def strict_mkdir(path, *args, **kwargs):
        error = legacy_path_error(path, limit=248, winerror=3)
        if error is not None:
            raise error
        return real_mkdir(path, *args, **kwargs)

    def strict_stat(path, *args, **kwargs):
        if not isinstance(path, int):
            error = legacy_path_error(path)
            if error is not None:
                raise error
        return real_stat(path, *args, **kwargs)

    def strict_scandir(path=".", *args, **kwargs):
        if not isinstance(path, int):
            error = legacy_path_error(path)
            if error is not None:
                raise error
        return real_scandir(path, *args, **kwargs)

    def strict_path_open(self, *args, **kwargs):
        error = legacy_path_error(self)
        if error is not None:
            raise error
        return real_path_open(self, *args, **kwargs)

    def strict_open(path, *args, **kwargs):
        error = legacy_path_error(path)
        if error is not None:
            raise error
        return real_open(path, *args, **kwargs)

    def strict_rmtree(path, *args, **kwargs):
        value = os.fspath(path)
        if not str(value).startswith("\\\\?\\") and target.is_relative_to(Path(value).absolute()) and len(str(target)) >= 260:
            error = OSError(206, "The filename or extension is too long")
            error.winerror = 206
            raise error
        return real_rmtree(path, *args, **kwargs)

    def strict_mkstemp(*args, **kwargs):
        directory = kwargs.get("dir")
        if directory is not None:
            candidate = Path(directory) / (str(kwargs.get("prefix", "")) + "x" * 8 + str(kwargs.get("suffix", "")))
            error = legacy_path_error(candidate)
            if error is not None:
                raise error
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(os, "mkdir", strict_mkdir)
    monkeypatch.setattr(os, "stat", strict_stat)
    monkeypatch.setattr(os, "scandir", strict_scandir)
    monkeypatch.setattr(Path, "open", strict_path_open)
    monkeypatch.setattr(projection.os, "open", strict_open)
    monkeypatch.setattr(projection.shutil, "rmtree", strict_rmtree)
    monkeypatch.setattr(projection.tempfile, "mkstemp", strict_mkstemp)

    projected = ensure_thread_skill_projection(projection_storage, thread_id, {"lesson"})

    assert projected is not None
    assert projected.public == expected_root / "public"
    assert not str(projected.public).startswith("\\\\?\\")
    assert projection.thread_skill_projection_exists(projection_storage, thread_id) is True
    assert extended_length_path(target).read_text(encoding="utf-8") == "projected through a long thread path\n"

    # Pin/publish flows enumerate and parse the projected tree under the same
    # simulated legacy Windows path limits.
    assert projection.thread_projection_skill_names(projected, app_config=env.config) == {"lesson"}
    published_names, published_revision = projection.read_published_thread_skill_view(
        projected,
        {"lesson"},
        app_config=env.config,
    )
    assert published_names == {"lesson"}
    assert published_revision is not None
    pin = projection.pin_thread_skill_view(
        projection_storage,
        thread_id,
        published_revision,
        skills=("lesson",),
        owner="long-path-owner",
        holder="long-path-holder",
        ttl_seconds=60.0,
        preserves=lambda _sig: True,
        app_config=env.config,
    )
    assert pin is not None
    pin.release()

    # Unchanged long-path projection must be recognized as fresh without rebuilding.
    rebuilds = 0
    real_rebuild = projection._rebuild_thread_locked

    def count_rebuild(*args, **kwargs):
        nonlocal rebuilds
        rebuilds += 1
        return real_rebuild(*args, **kwargs)

    monkeypatch.setattr(projection, "_rebuild_thread_locked", count_rebuild)
    cached = ensure_thread_skill_projection(projection_storage, thread_id, {"lesson"})
    assert cached is not None
    assert rebuilds == 0

    source_support.write_text("rebuilt through the same long thread path\n", encoding="utf-8")
    rebuilt = ensure_thread_skill_projection(projection_storage, thread_id, {"lesson"})

    assert rebuilt is not None
    assert rebuilds == 1
    assert extended_length_path(target).read_text(encoding="utf-8") == "rebuilt through the same long thread path\n"


def test_view_tampering_triggers_automatic_repair_on_ensure(projection_env) -> None:
    env = projection_env
    source = _write_skill(env.skills_root / "public", "demo-skill")
    projected = rebuild_skill_projections(env.storage)
    target = projected.public / "demo-skill" / "SKILL.md"

    target.write_text("MUTATED\n", encoding="utf-8")
    ensure_skill_projections(env.storage)
    assert target.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")

    env.storage.write_custom_skill("demo-user", "SKILL.md", _skill_content("demo-user", "original"))
    projected = rebuild_skill_projections(env.storage)
    user_target = projected.custom / "demo-user" / "SKILL.md"

    user_target.write_text("MUTATED_USER\n", encoding="utf-8")
    ensure_skill_projections(env.storage)
    assert user_target.read_text(encoding="utf-8") == _skill_content("demo-user", "original")


@pytest.mark.parametrize("category", ["public", "custom"])
def test_directory_mtime_drift_does_not_recopy_projection(projection_env, category) -> None:
    env = projection_env
    root = env.skills_root / "public" if category == "public" else env.storage.get_user_custom_root()
    for name in ("demo-a", "demo-b"):
        _write_skill(root, name)
    projected = ensure_skill_projections(env.storage)
    directory = getattr(projected, category) / "demo-a"
    stat = directory.stat()
    os.utime(directory, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))

    with patch.object(projection, "_copy_into_view", wraps=projection._copy_into_view) as copy:
        ensure_skill_projections(env.storage)

    assert copy.call_count == 0


@pytest.mark.parametrize("category", ["public", "custom"])
def test_source_directory_mtime_drift_does_not_recopy_projection(projection_env, category) -> None:
    env = projection_env
    root = env.skills_root / "public" if category == "public" else env.storage.get_user_custom_root()
    for name in ("demo-a", "demo-b"):
        _write_skill(root, name)
    ensure_skill_projections(env.storage)
    directory = root / "demo-b"
    stat = directory.stat()
    os.utime(directory, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))

    with patch.object(projection, "_copy_into_view", wraps=projection._copy_into_view) as copy:
        ensure_skill_projections(env.storage)

    assert copy.call_count == 0


def test_atomic_custom_skill_rewrite_refreshes_projection(projection_env) -> None:
    env = projection_env
    env.storage.write_custom_skill("demo-skill", "SKILL.md", _skill_content("demo-skill", "before"))
    projected = rebuild_skill_projections(env.storage)
    target = projected.custom / "demo-skill" / "SKILL.md"
    old_inode = target.stat().st_ino

    env.storage.write_custom_skill("demo-skill", "SKILL.md", _skill_content("demo-skill", "after"))

    assert "after" in target.read_text(encoding="utf-8")
    assert target.stat().st_ino != old_inode


def test_external_custom_skill_directory_target_update_refreshes_projection(projection_env, tmp_path: Path) -> None:
    env = projection_env
    external_skill_dir = tmp_path / "external-skills" / "linked-skill"
    source = _write_skill(external_skill_dir.parent, "linked-skill", "before")
    linked_skill_dir = env.storage.get_user_custom_root() / "linked-skill"
    linked_skill_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        linked_skill_dir.symlink_to(external_skill_dir, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink creation requires SeCreateSymbolicLinkPrivilege")
        raise

    projected = rebuild_skill_projections(env.storage)
    target = projected.custom / "linked-skill" / "SKILL.md"
    assert "before" in target.read_text(encoding="utf-8")

    source.write_text(_skill_content("linked-skill", "after"), encoding="utf-8")
    ensure_skill_projections(env.storage)

    assert "after" in target.read_text(encoding="utf-8")


def test_custom_content_write_keeps_unrelated_skill_visible_during_rebuild(projection_env, monkeypatch) -> None:
    env = projection_env
    env.storage.write_custom_skill("alpha", "SKILL.md", _skill_content("alpha"))
    env.storage.write_custom_skill("beta", "SKILL.md", _skill_content("beta", "before"))
    projected = rebuild_skill_projections(env.storage)
    alpha_view = projected.custom / "alpha" / "SKILL.md"

    from deerflow.skills import projection as projection_module

    real_stage_skill = projection_module._stage_skill
    staging_started = Event()
    release_staging = Event()

    def _delayed_stage_skill(*args, **kwargs):
        if not staging_started.is_set():
            staging_started.set()
            assert release_staging.wait(timeout=5)
        return real_stage_skill(*args, **kwargs)

    monkeypatch.setattr(projection_module, "_stage_skill", _delayed_stage_skill)

    with ThreadPoolExecutor(max_workers=1) as executor:
        write_future = executor.submit(env.storage.write_custom_skill, "beta", "SKILL.md", _skill_content("beta", "after"))
        assert staging_started.wait(timeout=5)
        unrelated_skill_remained_visible = alpha_view.is_file()
        release_staging.set()
        write_future.result(timeout=5)

    assert unrelated_skill_remained_visible
    assert "after" in (projected.custom / "beta" / "SKILL.md").read_text(encoding="utf-8")


def test_per_user_toggle_removes_custom_skill_before_returning(projection_env) -> None:
    env = projection_env
    env.storage.write_custom_skill("demo-skill", "SKILL.md", _skill_content("demo-skill"))
    projected = rebuild_skill_projections(env.storage)
    assert (projected.custom / "demo-skill" / "SKILL.md").is_file()

    env.storage.set_skill_enabled_state("demo-skill", False)

    assert not (projected.custom / "demo-skill").exists()


def test_managed_integration_projection_is_filtered_per_user(projection_env) -> None:
    env = projection_env
    integration_root = env.paths.integration_skills_dir()
    _write_skill(integration_root / "lark-cli", "lark-doc")

    alice_projection = rebuild_skill_projections(env.storage)
    alice_skill = alice_projection.integrations / "lark-cli" / "lark-doc" / "SKILL.md"
    assert alice_skill.is_file()

    env.storage.set_skill_enabled_state("lark-doc", False)
    assert not alice_skill.exists()

    bob_storage = UserScopedSkillStorage("bob", host_path=str(env.skills_root), app_config=env.config)
    bob_projection = rebuild_skill_projections(bob_storage)
    assert (bob_projection.integrations / "lark-cli" / "lark-doc" / "SKILL.md").is_file()


def test_thread_projection_enforces_agent_allowlist_across_skill_categories(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "public-allowed")
    _write_skill(env.skills_root / "public", "public-denied")
    env.storage.write_custom_skill("custom-allowed", "SKILL.md", _skill_content("custom-allowed"))
    env.storage.write_custom_skill("custom-denied", "SKILL.md", _skill_content("custom-denied"))
    integration_root = env.paths.integration_skills_dir() / "provider"
    _write_skill(integration_root, "integration-allowed")
    _write_skill(integration_root, "integration-denied")

    projected = ensure_thread_skill_projection(
        env.storage,
        "thread-1",
        {"public-allowed", "custom-allowed", "integration-allowed"},
    )

    assert projected is not None
    assert (projected.public / "public-allowed" / "SKILL.md").is_file()
    assert not (projected.public / "public-denied").exists()
    assert (projected.custom / "custom-allowed" / "SKILL.md").is_file()
    assert not (projected.custom / "custom-denied").exists()
    assert (projected.integrations / "provider" / "integration-allowed" / "SKILL.md").is_file()
    assert not (projected.integrations / "provider" / "integration-denied").exists()


def test_thread_projection_rejects_symlink_escape_to_omitted_skill(
    projection_env,
) -> None:
    env = projection_env
    allowed_file = _write_skill(env.skills_root / "public", "public-allowed")
    _write_skill(env.skills_root / "public", "public-denied", "DENIED_MARKER")
    leak = allowed_file.parent / "leak.md"
    try:
        leak.symlink_to(Path("..") / "public-denied" / "SKILL.md")
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink creation requires SeCreateSymbolicLinkPrivilege")
        raise

    with pytest.raises(ValueError, match="symlink escapes its package"):
        ensure_thread_skill_projection(
            env.storage,
            "thread-symlink-escape",
            {"public-allowed"},
        )

    root = env.paths.thread_skills_view_dir(
        "thread-symlink-escape",
        user_id="alice",
    )
    assert all(list((root / category).iterdir()) == [] for category in ("public", "custom", "legacy", "integrations"))
    assert not (root / ".projection-manifest.json").exists()


def test_thread_projection_exposes_only_effective_same_name_winner(
    projection_env,
) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "shadowed-skill", "public copy")
    env.storage.write_custom_skill(
        "shadowed-skill",
        "SKILL.md",
        _skill_content("shadowed-skill", "custom copy"),
    )

    projected = ensure_thread_skill_projection(
        env.storage,
        "thread-shadowing",
        {"shadowed-skill"},
    )

    assert projected is not None
    assert not (projected.public / "shadowed-skill").exists()
    custom_file = projected.custom / "shadowed-skill" / "SKILL.md"
    assert custom_file.is_file()
    assert "custom copy" in custom_file.read_text(encoding="utf-8")


def test_thread_projection_enforces_allowlist_for_legacy_skills(
    projection_env,
) -> None:
    env = projection_env
    _write_skill(env.skills_root / "custom", "legacy-allowed")
    _write_skill(env.skills_root / "custom", "legacy-denied")

    projected = ensure_thread_skill_projection(
        env.storage,
        "thread-legacy",
        {"legacy-allowed"},
    )

    assert projected is not None
    assert (projected.legacy / "legacy-allowed" / "SKILL.md").is_file()
    assert not (projected.legacy / "legacy-denied").exists()


def test_thread_projection_intersects_agent_allowlist_with_deployment_state(
    projection_env,
) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "deployment-disabled")
    env.extensions.skills["deployment-disabled"] = SkillStateConfig(enabled=False)

    projected = ensure_thread_skill_projection(
        env.storage,
        "thread-disabled",
        {"deployment-disabled"},
    )

    assert projected is not None
    assert not (projected.public / "deployment-disabled").exists()


def test_empty_agent_allowlist_projects_no_business_skills(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "public-skill")
    env.storage.write_custom_skill("custom-skill", "SKILL.md", _skill_content("custom-skill"))

    projected = ensure_thread_skill_projection(env.storage, "thread-empty", set())

    assert projected is not None
    for category in (projected.public, projected.custom, projected.legacy, projected.integrations):
        assert list(category.iterdir()) == []


def test_unrestricted_thread_without_policy_keeps_shared_projection(
    projection_env,
) -> None:
    env = projection_env

    projected = ensure_thread_skill_projection(
        env.storage,
        "thread-unrestricted",
        None,
    )

    assert projected is None
    assert not env.paths.thread_skills_view_dir(
        "thread-unrestricted",
        user_id="alice",
    ).exists()


def test_unrestricted_run_reuses_existing_thread_mount_with_full_enabled_view(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _write_skill(env.skills_root / "public", "beta")

    projected = ensure_thread_skill_projection(env.storage, "thread-switch", {"alpha"})
    assert projected is not None
    category_inodes = {category: getattr(projected, category).stat().st_ino for category in ("public", "custom", "legacy", "integrations")}
    assert (projected.public / "alpha" / "SKILL.md").is_file()
    assert not (projected.public / "beta").exists()

    unrestricted = ensure_thread_skill_projection(env.storage, "thread-switch", None)

    assert unrestricted == projected
    assert (projected.public / "alpha" / "SKILL.md").is_file()
    assert (projected.public / "beta" / "SKILL.md").is_file()
    assert {category: getattr(projected, category).stat().st_ino for category in ("public", "custom", "legacy", "integrations")} == category_inodes


@pytest.mark.parametrize("available_skills", [{"request-only"}, None], ids=["allowlist", "unrestricted"])
@pytest.mark.parametrize("user_scoped", [True, False], ids=["user-scoped", "local"])
def test_lead_projects_injected_skills_into_the_sandbox(projection_env, monkeypatch, available_skills, user_scoped) -> None:
    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.config.app_config import AppConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox.local.local_sandbox_provider import LocalSandboxProvider
    from deerflow.skills.storage.local_skill_storage import LocalSkillStorage

    env = projection_env
    _write_skill(env.skills_root / "public", "default-only")
    app_config = AppConfig(sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider", allow_host_bash=False))
    app_config.skills.path = str(env.skills_root)
    request_root = env.root / "request-skills"
    skill = _write_skill(request_root / "public", "request-only")
    (skill.parent / "info.txt").write_text("request support file", encoding="utf-8")
    _write_skill(request_root / "public", "another-skill")
    _write_skill(request_root / "public", "disabled-skill")
    env.extensions.skills["disabled-skill"] = SkillStateConfig(enabled=False)
    kwargs = {"host_path": str(request_root), "app_config": app_config}
    storage = UserScopedSkillStorage("alice", **kwargs) if user_scoped else LocalSkillStorage(**kwargs)

    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.sandbox.security.get_app_config", lambda: app_config)
    provider = LocalSandboxProvider()
    monkeypatch.setattr("deerflow.sandbox.middleware.get_sandbox_provider", lambda: provider)
    middlewares = build_middlewares(
        {"configurable": {}},
        app_config=app_config,
        model_name=None,
        user_id="alice",
        available_skills=available_skills,
        skill_storage=storage,
    )
    sandbox_middleware = next(m for m in middlewares if isinstance(m, SandboxMiddleware))
    thread_id = "thread-injected"
    projection = sandbox_middleware._prepare_agent_skill_projection(thread_id, user_id="alice")
    assert projection is not None

    sandbox = provider.get(provider.acquire(thread_id, user_id="alice"))
    assert sandbox is not None
    assert sandbox.read_file("/mnt/skills/public/request-only/SKILL.md") == skill.read_text(encoding="utf-8")
    assert sandbox.read_file("/mnt/skills/public/request-only/info.txt") == "request support file"
    assert (projection.public / "another-skill").exists() == (available_skills is None)
    assert not (projection.public / "default-only").exists()
    assert not (projection.public / "disabled-skill").exists()

    restored = SandboxMiddleware()._prepare_agent_skill_projection(thread_id, user_id="alice")
    assert restored == projection
    assert not (projection.public / "request-only").exists()
    assert (projection.public / "default-only" / "SKILL.md").is_file()


def test_lead_rejects_projection_from_another_users_storage(projection_env, monkeypatch) -> None:
    env = projection_env
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: env.config)
    monkeypatch.setattr("deerflow.sandbox.middleware.get_sandbox_provider", lambda: SimpleNamespace(supports_agent_skill_isolation=True))
    middleware = SandboxMiddleware(skill_storage=env.storage)

    with pytest.raises(ValueError, match="storage owner"):
        middleware._prepare_agent_skill_projection("thread-wrong-owner", user_id="bob")

    assert not env.paths.thread_skills_view_dir("thread-wrong-owner", user_id="alice").exists()


def test_subagent_non_owner_preserves_restricted_lead_projection(
    projection_env,
    monkeypatch,
) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "allowed")
    _write_skill(env.skills_root / "public", "omitted")
    provider = SimpleNamespace(supports_agent_skill_isolation=True)
    monkeypatch.setattr(
        "deerflow.sandbox.middleware.get_sandbox_provider",
        lambda: provider,
    )
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: env.config)
    monkeypatch.setattr(
        "deerflow.skills.storage.get_or_new_user_skill_storage",
        lambda *_args, **_kwargs: env.storage,
    )

    lead = SandboxMiddleware(available_skills={"allowed"})
    projected = lead._prepare_agent_skill_projection(
        "thread-delegation",
        user_id="alice",
    )
    assert projected is not None
    assert (projected.public / "allowed" / "SKILL.md").is_file()
    assert not (projected.public / "omitted").exists()

    subagent = SandboxMiddleware(
        available_skills=None,
        owns_agent_skill_projection=False,
    )
    assert (
        subagent._prepare_agent_skill_projection(
            "thread-delegation",
            user_id="alice",
        )
        is None
    )
    assert (projected.public / "allowed" / "SKILL.md").is_file()
    assert not (projected.public / "omitted").exists()


@pytest.mark.anyio
async def test_delegated_skill_files_are_available_only_to_the_matching_agent(projection_env, monkeypatch) -> None:
    import importlib
    import sys

    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from deerflow import subagents
    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.middlewares.skill_context import SKILL_CONTEXT_ENTRY_KEY
    from deerflow.agents.middlewares.thread_data_middleware import ThreadDataMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.config.subagents_config import CustomSubagentConfig, SubagentsAppConfig
    from deerflow.sandbox.local.local_sandbox_provider import LocalSandboxProvider
    from deerflow.sandbox.sandbox_provider import reset_sandbox_provider, set_sandbox_provider
    from deerflow.sandbox.skill_view import SHARED_THREAD_SKILL_VIEW_KEY
    from deerflow.sandbox.tools import read_file_tool
    from deerflow.skills.storage.local_skill_storage import LocalSkillStorage
    from deerflow.subagents.config import SubagentConfig

    # Restore the suite-level import stub after exercising the real assembly.
    monkeypatch.setattr(subagents, "executor", None, raising=False)
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor_module = importlib.import_module("deerflow.subagents.executor")

    class ReadModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    app_config = AppConfig(
        models=[ModelConfig(name="test-model", use="langchain_openai:ChatOpenAI", model="test-model")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider", allow_host_bash=False),
        subagents=SubagentsAppConfig(custom_agents={"specialist": CustomSubagentConfig(description="Specialist", system_prompt="Read skills.", skills=["specialist-skill"])}),
    )
    app_config.authorization.enabled = False
    app_config.skills.path = str(projection_env.skills_root)
    skill = _write_skill(projection_env.skills_root / "public", "specialist-skill")
    (skill.parent / "helper.py").write_text("support contents", encoding="utf-8")
    _write_skill(projection_env.skills_root / "public", "other-skill")

    thread_id = "thread-delegation"
    user_id = "alice"
    projection_env.paths.ensure_thread_dirs(thread_id, user_id=user_id)
    workspace = projection_env.paths.sandbox_work_dir(thread_id, user_id=user_id)
    (workspace / "handoff.txt").write_text("shared workspace contents", encoding="utf-8")
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.sandbox.security.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.agents.middlewares.thread_data_middleware.get_paths", lambda: projection_env.paths)
    monkeypatch.setattr("deerflow.skills.storage.get_or_new_user_skill_storage", lambda *_args, **_kwargs: projection_env.storage)
    provider = LocalSandboxProvider()
    set_sandbox_provider(provider)

    paths = {
        "skill": "/mnt/skills/public/specialist-skill/SKILL.md",
        "support": "/mnt/skills/public/specialist-skill/helper.py",
        "handoff": "/mnt/user-data/workspace/handoff.txt",
    }

    def make_model(**_kwargs):
        return ReadModel(
            responses=[
                AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": path}, "id": name} for name, path in paths.items()]),
                AIMessage(content="Done"),
            ]
        )

    async def read_with(agent, state, *, is_subagent=False):
        context = {"thread_id": thread_id, "user_id": user_id, "is_subagent": is_subagent}
        result = await agent.ainvoke(
            state,
            config={"recursion_limit": 100},
            context=context,
        )
        reads = {message.tool_call_id: message for message in result["messages"] if isinstance(message, ToolMessage)}
        return result["sandbox"], reads, context.get(SHARED_THREAD_SKILL_VIEW_KEY)

    async def read_as_lead(middlewares, inherited=None):
        agent = create_agent(
            model=make_model(),
            tools=[read_file_tool],
            middleware=[mw for mw in middlewares if isinstance(mw, (ThreadDataMiddleware, SandboxMiddleware, ToolErrorHandlingMiddleware))],
        )
        state = {"messages": [HumanMessage(content="Read the assigned files.")]}
        if inherited is not None:
            state["sandbox"] = inherited
        return await read_with(agent, state)

    async def read_as_subagent(name, skills, inherited, *, parent_skills=None):
        executor = executor_module.SubagentExecutor(
            config=SubagentConfig(name=name, description="Read skills.", model="test-model", skills=skills),
            tools=[read_file_tool],
            app_config=app_config,
            sandbox_state=inherited,
            thread_id=thread_id,
            user_id=user_id,
            parent_sandbox_skills=parent_skills,
        )
        state, tools, deferred_setup = await executor._build_initial_state("Read the assigned files.")
        agent = await executor._create_agent(tools=tools, deferred_setup=deferred_setup)
        return await read_with(agent, state, is_subagent=True)

    monkeypatch.setattr(executor_module, "create_chat_model", make_model)

    try:
        lead_middlewares = build_middlewares(
            {"configurable": {"subagent_enabled": True}, "metadata": {"allowed_subagents": ["specialist"]}},
            model_name=None,
            available_skills=set(),
            app_config=app_config,
            user_id=user_id,
        )
        lead, lead_reads, lead_view = await read_as_lead(lead_middlewares)
        assert lead_view == ()
        specialist, specialist_reads, _ = await read_as_subagent("specialist", ["specialist-skill"], lead, parent_skills=lead_view)
        other, other_reads, _ = await read_as_subagent("other", ["other-skill"], lead, parent_skills=lead_view)
        matching, matching_reads, _ = await read_as_subagent("matching", [], lead, parent_skills=lead_view)
        _, lead_reads_after, _ = await read_as_lead(lead_middlewares, lead)

        assert len({s["sandbox_id"] for s in (lead, specialist, other)}) == 3
        assert matching["sandbox_id"] == lead["sandbox_id"]
        for reads in (lead_reads, lead_reads_after, other_reads, matching_reads):
            assert reads["skill"].status == reads["support"].status == "error"
            assert SKILL_CONTEXT_ENTRY_KEY not in reads["skill"].additional_kwargs
        assert specialist_reads["skill"].status == specialist_reads["support"].status == "success"
        assert specialist_reads["skill"].additional_kwargs[SKILL_CONTEXT_ENTRY_KEY]["path"] == paths["skill"]
        assert specialist_reads["support"].content == "support contents"
        for reads in (lead_reads, specialist_reads, other_reads, matching_reads):
            assert reads["handoff"].content == "shared workspace contents"

        injected_root = projection_env.root / "request-skills"
        injected_skill = _write_skill(injected_root / "public", "specialist-skill", "injected content")
        (injected_skill.parent / "helper.py").write_text("injected support", encoding="utf-8")
        injected_middlewares = build_middlewares(
            {"configurable": {"subagent_enabled": True}},
            model_name=None,
            available_skills={"specialist-skill"},
            app_config=app_config,
            user_id=user_id,
            skill_storage=LocalSkillStorage(host_path=str(injected_root), app_config=app_config),
        )
        injected_lead, injected_reads, injected_view = await read_as_lead(injected_middlewares)
        assert injected_view is None
        assert injected_reads["support"].content == "injected support"
        child, child_reads, _ = await read_as_subagent("specialist", ["specialist-skill"], injected_lead, parent_skills=injected_view)
        assert child["sandbox_id"] != injected_lead["sandbox_id"]
        assert child_reads["support"].content == "support contents"

        stale_name_middlewares = build_middlewares(
            {"configurable": {"subagent_enabled": True}},
            model_name=None,
            available_skills={"specialist-skill", "missing-or-disabled"},
            app_config=app_config,
            user_id=user_id,
        )
        stale_lead, _, stale_view = await read_as_lead(stale_name_middlewares)
        assert stale_view == ("specialist-skill",)
        inherited_child, inherited_reads, _ = await read_as_subagent(
            "inherited",
            ["specialist-skill", "missing-or-disabled"],
            stale_lead,
            parent_skills=stale_view,
        )
        assert inherited_child["sandbox_id"] == stale_lead["sandbox_id"]
        assert inherited_reads["support"].content == "support contents"
    finally:
        reset_sandbox_provider()


def test_thread_projection_revokes_removed_skill_before_repopulation(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _write_skill(env.skills_root / "public", "beta")
    projected = ensure_thread_skill_projection(env.storage, "thread-update", {"alpha", "beta"})
    assert projected is not None

    from deerflow.skills import projection as projection_module

    real_stage_skill = projection_module._stage_skill
    staging_started = Event()
    release_staging = Event()

    def _delayed_stage_skill(*args, **kwargs):
        if not staging_started.is_set():
            staging_started.set()
            assert release_staging.wait(timeout=5)
        return real_stage_skill(*args, **kwargs)

    monkeypatch.setattr(projection_module, "_stage_skill", _delayed_stage_skill)
    with ThreadPoolExecutor(max_workers=1) as executor:
        rebuild = executor.submit(ensure_thread_skill_projection, env.storage, "thread-update", {"alpha"})
        assert staging_started.wait(timeout=5)
        beta_was_revoked = not (projected.public / "beta").exists()
        release_staging.set()
        rebuild.result(timeout=5)

    assert beta_was_revoked
    assert (projected.public / "alpha" / "SKILL.md").is_file()
    assert not (projected.public / "beta").exists()


def test_disabling_custom_skill_hides_only_target_while_rebuilding(projection_env, monkeypatch) -> None:
    env = projection_env
    env.storage.write_custom_skill("alpha", "SKILL.md", _skill_content("alpha"))
    env.storage.write_custom_skill("beta", "SKILL.md", _skill_content("beta"))
    projected = rebuild_skill_projections(env.storage)

    from deerflow.skills import projection as projection_module

    real_stage_skill = projection_module._stage_skill
    staging_started = Event()
    release_staging = Event()

    def _delayed_stage_skill(*args, **kwargs):
        if not staging_started.is_set():
            staging_started.set()
            assert release_staging.wait(timeout=5)
        return real_stage_skill(*args, **kwargs)

    monkeypatch.setattr(projection_module, "_stage_skill", _delayed_stage_skill)

    with ThreadPoolExecutor(max_workers=1) as executor:
        disable_future = executor.submit(env.storage.set_skill_enabled_state, "beta", False)
        assert staging_started.wait(timeout=5)
        alpha_remained_visible = (projected.custom / "alpha" / "SKILL.md").is_file()
        beta_was_hidden = not (projected.custom / "beta").exists()
        release_staging.set()
        disable_future.result(timeout=5)

    assert alpha_remained_visible
    assert beta_was_hidden


def test_disabling_namespaced_skill_hides_its_real_projection_path(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "custom" / "team", "helper")
    projected = rebuild_skill_projections(env.storage)
    target = projected.legacy / "team" / "helper"
    assert (target / "SKILL.md").is_file()

    with skill_projection_mutation(env.storage, "user", remove_names=("helper",)):
        env.storage._write_skill_states({"helper": {"enabled": False}})
        assert not target.exists()

    assert not target.exists()


def test_disabling_duplicate_namespaced_public_skills_hides_every_path(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public" / "team-a", "helper")
    _write_skill(env.skills_root / "public" / "team-b", "helper")
    projected = rebuild_skill_projections(env.storage)
    targets = [projected.public / team / "helper" for team in ("team-a", "team-b")]
    assert all((target / "SKILL.md").is_file() for target in targets)

    with skill_projection_mutation(env.storage, "public", remove_names=("helper",)):
        env.extensions.skills["helper"] = SkillStateConfig(enabled=False)
        assert all(not target.exists() for target in targets)

    assert all(not target.exists() for target in targets)


def test_mutation_failure_clears_projection_scope(projection_env) -> None:
    env = projection_env
    env.storage.write_custom_skill("alpha", "SKILL.md", _skill_content("alpha"))
    projected = rebuild_skill_projections(env.storage)
    manifest = projected.custom.parent / ".projection-manifest.json"
    assert (projected.custom / "alpha" / "SKILL.md").is_file()

    with pytest.raises(OSError, match="mutation failed"):
        with skill_projection_mutation(env.storage, "user"):
            raise OSError("mutation failed")

    assert list(projected.custom.iterdir()) == []
    assert list(projected.legacy.iterdir()) == []
    assert list(projected.integrations.iterdir()) == []
    assert not manifest.exists()


def test_targeted_removal_failure_clears_drifted_projection_scope(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public" / "team", "helper")
    projected = rebuild_skill_projections(env.storage)
    manifest = projected.public.parent / ".projection-manifest.json"
    namespace = projected.public / "team"
    shutil.rmtree(namespace)
    namespace.write_text("drifted file", encoding="utf-8")

    with pytest.raises(NotADirectoryError):
        with skill_projection_mutation(env.storage, "public", remove_names=("helper",)):
            env.extensions.skills["helper"] = SkillStateConfig(enabled=False)

    assert list(projected.public.iterdir()) == []
    assert not manifest.exists()


def test_targeted_removal_drift_check_raises_when_underlying_unlink_swallows_error(projection_env, monkeypatch) -> None:
    """Explicit drift check raises NotADirectoryError even if underlying unlink would swallow ENOENT (Windows semantics)."""
    env = projection_env
    _write_skill(env.skills_root / "public" / "team", "helper")
    projected = rebuild_skill_projections(env.storage)
    manifest = projected.public.parent / ".projection-manifest.json"
    namespace = projected.public / "team"
    shutil.rmtree(namespace)
    namespace.write_text("drifted file", encoding="utf-8")

    from deerflow.skills import projection as projection_module

    # Simulate Windows Path.unlink(missing_ok=True) semantics where file-in-path
    # returns ENOENT and is swallowed, so underlying removal would not raise ENOTDIR.
    monkeypatch.setattr(projection_module, "_remove_projection_entry", lambda _target: None)

    with pytest.raises(NotADirectoryError, match="Projection namespace drifted to a file"):
        with skill_projection_mutation(env.storage, "public", remove_names=("helper",)):
            env.extensions.skills["helper"] = SkillStateConfig(enabled=False)

    assert list(projected.public.iterdir()) == []
    assert not manifest.exists()


def test_user_custom_skill_replaces_legacy_projection(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "custom", "legacy-skill")
    projected = rebuild_skill_projections(env.storage)
    assert (projected.legacy / "legacy-skill" / "SKILL.md").is_file()

    env.storage.write_custom_skill("custom-skill", "SKILL.md", _skill_content("custom-skill"))

    assert (projected.custom / "custom-skill" / "SKILL.md").is_file()
    assert list(projected.legacy.iterdir()) == []


@pytest.mark.parametrize("category", ["custom", "legacy"])
def test_ensure_user_projection_uses_fresh_global_state_across_workers(projection_env, category: str) -> None:
    env = projection_env
    skill_name = f"{category}-skill"
    source_root = env.storage.get_user_custom_root() if category == "custom" else env.skills_root / "custom"
    _write_skill(source_root, skill_name)
    projected = rebuild_skill_projections(env.storage)
    target = getattr(projected, category) / skill_name / "SKILL.md"
    manifest = projected.custom.parent / ".projection-manifest.json"
    assert target.is_file()
    assert manifest.is_file()

    fresh_extensions = ExtensionsConfig()
    fresh_extensions.skills[skill_name] = SkillStateConfig(enabled=False)
    with patch("deerflow.config.extensions_config.ExtensionsConfig.from_file", return_value=fresh_extensions):
        ensure_skill_projections(env.storage)
        assert not target.exists()
        assert manifest.is_file()
        rebuilt_manifest = manifest.read_text(encoding="utf-8")

        # The rebuilt manifest must not mark the stale visible view as fresh.
        ensure_skill_projections(env.storage)
        assert not target.exists()
        assert manifest.read_text(encoding="utf-8") == rebuilt_manifest


def test_ensure_repairs_direct_atomic_source_replacement(projection_env) -> None:
    env = projection_env
    source = _write_skill(env.skills_root / "public", "demo-skill", "before")
    projected = rebuild_skill_projections(env.storage)
    target = projected.public / "demo-skill" / "SKILL.md"
    old_projected_inode = target.stat().st_ino

    replacement = source.with_suffix(".replacement")
    replacement.write_text(_skill_content("demo-skill", "after"), encoding="utf-8")
    replacement.replace(source)
    ensure_skill_projections(env.storage)

    assert "after" in target.read_text(encoding="utf-8")
    assert target.stat().st_ino != old_projected_inode


def test_ensure_without_source_changes_keeps_projected_inode(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "demo-skill")
    projected = rebuild_skill_projections(env.storage)
    target = projected.public / "demo-skill" / "SKILL.md"
    projected_inode = target.stat().st_ino

    ensure_skill_projections(env.storage)

    assert target.stat().st_ino == projected_inode


def test_ensure_steady_state_public_signature_checks_do_not_serialize(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "demo-skill")
    rebuild_skill_projections(env.storage)

    from deerflow.skills import projection as projection_module

    real_source_signature = projection_module._source_signature
    public_signatures = Barrier(2, timeout=2)

    def _synchronized_source_signature(storage, scope):
        if scope == "public":
            public_signatures.wait()
        return real_source_signature(storage, scope)

    monkeypatch.setattr(projection_module, "_source_signature", _synchronized_source_signature)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(ensure_skill_projections, env.storage) for _ in range(2)]
        for future in futures:
            future.result(timeout=5)


def test_unlocked_public_snapshot_detects_manifest_change_during_signature_scan(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "demo-skill")
    projected = rebuild_skill_projections(env.storage)
    manifest = projected.public.parent / ".projection-manifest.json"

    from deerflow.skills import projection as projection_module

    real_source_signature = projection_module._source_signature
    signature_read = Event()
    release_signature = Event()

    def _delayed_source_signature(storage, scope):
        signature = real_source_signature(storage, scope)
        if scope == "public":
            signature_read.set()
            assert release_signature.wait(timeout=5)
        return signature

    monkeypatch.setattr(projection_module, "_source_signature", _delayed_source_signature)

    with ThreadPoolExecutor(max_workers=1) as executor:
        ensure_future = executor.submit(ensure_skill_projections, env.storage)
        assert signature_read.wait(timeout=5)
        manifest.unlink()
        release_signature.set()
        ensure_future.result(timeout=5)

    assert manifest.is_file()


def test_concurrent_stale_public_ensure_rebuilds_once_after_lock_recheck(projection_env) -> None:
    env = projection_env
    source = _write_skill(env.skills_root / "public", "demo-skill", "before")
    rebuild_skill_projections(env.storage)

    replacement = source.with_suffix(".replacement")
    replacement.write_text(_skill_content("demo-skill", "after"), encoding="utf-8")
    replacement.replace(source)

    from deerflow.skills import projection as projection_module

    with patch.object(projection_module, "_rebuild_public_locked", wraps=projection_module._rebuild_public_locked) as rebuild:
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(ensure_skill_projections, [env.storage] * 8))

    assert rebuild.call_count == 1


def test_rebuild_keeps_category_root_inode_stable(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "demo-skill")
    projected = rebuild_skill_projections(env.storage)
    root_inode = projected.public.stat().st_ino

    env.extensions.skills["demo-skill"] = SkillStateConfig(enabled=False)
    rebuild_skill_projections(env.storage)

    assert projected.public.stat().st_ino == root_inode


def test_rebuild_failure_clears_old_projection(projection_env, monkeypatch) -> None:
    env = projection_env
    source = _write_skill(env.skills_root / "public", "demo-skill", "before")
    projected = rebuild_skill_projections(env.storage)
    assert (projected.public / "demo-skill" / "SKILL.md").is_file()

    replacement = source.with_suffix(".replacement")
    replacement.write_text(_skill_content("demo-skill", "after"), encoding="utf-8")
    replacement.replace(source)
    monkeypatch.setattr(
        "deerflow.skills.projection._stage_skill",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )

    with pytest.raises(OSError, match="disk full"):
        ensure_skill_projections(env.storage)

    assert list(projected.public.iterdir()) == []


def test_signature_failure_clears_old_projection_and_manifest(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "demo-skill")
    projected = rebuild_skill_projections(env.storage)
    manifest = projected.public.parent / ".projection-manifest.json"
    assert (projected.public / "demo-skill" / "SKILL.md").is_file()
    assert manifest.is_file()

    monkeypatch.setattr(
        "deerflow.skills.projection._source_signature",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError("source metadata unavailable")),
    )

    with pytest.raises(PermissionError, match="source metadata unavailable"):
        ensure_skill_projections(env.storage)

    assert list(projected.public.iterdir()) == []
    assert not manifest.exists()


def test_boot_ensures_public_projection_without_scanning_known_users(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "public-skill")
    _write_skill(env.paths.user_custom_skills_dir("bob"), "custom-skill")

    def _unexpected_user_storage(*_args, **_kwargs):
        raise AssertionError("gateway boot must not enumerate user skill storage")

    monkeypatch.setattr("deerflow.skills.storage.get_or_new_user_skill_storage", _unexpected_user_storage)

    assert ensure_public_skill_projection(app_config=env.config) is True

    assert (env.paths.public_skills_view_dir / "public-skill" / "SKILL.md").is_file()
    assert not env.paths.user_custom_skills_view_dir("bob").exists()

    bob_storage = UserScopedSkillStorage("bob", host_path=str(env.skills_root), app_config=env.config)
    ensure_skill_projections(bob_storage)
    assert (env.paths.user_custom_skills_view_dir("bob") / "custom-skill" / "SKILL.md").is_file()


def test_boot_public_projection_failure_is_fail_closed_without_aborting(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "public-skill", "before")
    rebuild_skill_projections(env.storage, include_user=False)
    monkeypatch.setattr(
        "deerflow.skills.projection._source_signature",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError("source unavailable")),
    )

    assert ensure_public_skill_projection(app_config=env.config) is False

    assert list(env.paths.public_skills_view_dir.iterdir()) == []


def test_boot_public_storage_factory_failure_is_fail_closed_without_aborting(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "public-skill")
    rebuild_skill_projections(env.storage, include_user=False)
    monkeypatch.setattr(
        "deerflow.skills.storage.get_or_new_skill_storage",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("storage init failed")),
    )

    assert ensure_public_skill_projection(app_config=env.config) is False
    assert list(env.paths.public_skills_view_dir.iterdir()) == []


def test_boot_factory_failure_cleanup_waits_for_concurrent_public_rebuild(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "public-skill")
    from deerflow.skills import projection as projection_module

    before_manifest = Event()
    release_rebuild = Event()
    cleanup_finished = Event()
    real_write_manifest = projection_module._write_manifest

    def _delayed_write_manifest(*args, **kwargs):
        before_manifest.set()
        assert release_rebuild.wait(timeout=5)
        real_write_manifest(*args, **kwargs)

    monkeypatch.setattr(projection_module, "_write_manifest", _delayed_write_manifest)
    monkeypatch.setattr(
        "deerflow.skills.storage.get_or_new_skill_storage",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("storage init failed")),
    )

    def _rebuild() -> None:
        rebuild_skill_projections(env.storage, include_user=False)

    def _fail_boot_ensure() -> None:
        assert ensure_public_skill_projection(app_config=env.config) is False
        cleanup_finished.set()

    with ThreadPoolExecutor(max_workers=2) as executor:
        rebuild_future = executor.submit(_rebuild)
        assert before_manifest.wait(timeout=5)
        cleanup_future = executor.submit(_fail_boot_ensure)
        cleanup_waited_for_rebuild = not cleanup_finished.wait(timeout=0.2)
        release_rebuild.set()
        rebuild_future.result(timeout=5)
        cleanup_future.result(timeout=5)

    assert cleanup_waited_for_rebuild
    assert list(env.paths.public_skills_view_dir.iterdir()) == []
    assert not (env.paths.public_skills_view_dir.parent / ".projection-manifest.json").exists()


@pytest.mark.anyio
async def test_archive_install_is_projected_before_return(projection_env, monkeypatch, tmp_path) -> None:
    from deerflow.skills.security_scanner import ScanResult

    env = projection_env
    archive = tmp_path / "archive-skill.skill"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("archive-skill/SKILL.md", _skill_content("archive-skill"))
        bundle.writestr("archive-skill/references/guide.md", "# Guide\n")

    async def _allow_scan(*_args, **_kwargs):
        return ScanResult(decision="allow", reason="test")

    monkeypatch.setattr("deerflow.skills.installer.scan_skill_content", _allow_scan)

    result = await env.storage.ainstall_skill_from_archive(archive)

    projected = env.paths.user_custom_skills_view_dir("alice") / "archive-skill"
    assert result["success"] is True
    assert (projected / "SKILL.md").is_file()
    assert (projected / "references" / "guide.md").read_text(encoding="utf-8") == "# Guide\n"


def test_concurrent_custom_skill_writes_do_not_lose_projected_entries(projection_env) -> None:
    env = projection_env
    names = [f"skill-{index}" for index in range(8)]

    def _write(name: str) -> None:
        env.storage.write_custom_skill(name, "SKILL.md", _skill_content(name))

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(_write, names))

    projected_names = {path.name for path in env.paths.user_custom_skills_view_dir("alice").iterdir()}
    assert projected_names == set(names)


def test_concurrent_custom_skill_toggles_do_not_lose_state(projection_env) -> None:
    env = projection_env
    names = ("skill-a", "skill-b")
    for name in names:
        env.storage.write_custom_skill(name, "SKILL.md", _skill_content(name))

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda name: env.storage.set_skill_enabled_state(name, False), names))

    assert env.storage._read_skill_states() == {
        "skill-a": {"enabled": False},
        "skill-b": {"enabled": False},
    }
    assert list(env.paths.user_custom_skills_view_dir("alice").iterdir()) == []


@pytest.mark.parametrize("permanent_error", [False, True])
def test_projection_read_windows_lock_retries_only_contention(tmp_path, monkeypatch, permanent_error):
    import errno

    from deerflow.skills import projection

    calls = []

    class FakeMsvcrt:
        LK_NBLCK = 2
        LK_UNLCK = 0

        @staticmethod
        def locking(fd, operation, length):
            calls.append(operation)
            if operation == FakeMsvcrt.LK_NBLCK and len(calls) == 1:
                raise OSError(errno.EBADF if permanent_error else errno.EACCES, "Lock unavailable")

    monkeypatch.setattr(projection, "fcntl", None)
    monkeypatch.setattr(projection, "msvcrt", FakeMsvcrt, raising=False)
    storage = SimpleNamespace(user_id=None, get_skills_root_path=lambda: tmp_path)
    if not permanent_error:
        with projection.skill_projection_read_lock(storage, timeout=1):
            assert calls == [FakeMsvcrt.LK_NBLCK] * 2
        assert calls == [FakeMsvcrt.LK_NBLCK] * 2 + [FakeMsvcrt.LK_UNLCK]
    else:
        with pytest.raises(OSError) as caught:
            with projection.skill_projection_read_lock(storage, timeout=1):
                pytest.fail("Must not enter after a permanent lock error")
        assert caught.value.errno == errno.EBADF
        assert calls == [FakeMsvcrt.LK_NBLCK]


def test_thread_projection_stays_fresh_when_view_metadata_drifts(projection_env) -> None:
    """Identical bytes with new inodes/timestamps never trigger another copy."""
    from deerflow.skills import projection as projection_module

    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    projected = ensure_thread_skill_projection(env.storage, "thread-view-drift", {"alpha"})
    target = projected.public / "alpha" / "SKILL.md"
    original = target.read_bytes()
    with patch.object(projection_module, "_rebuild_thread_locked", wraps=projection_module._rebuild_thread_locked) as rebuild:
        for offset in range(3):
            replacement = target.with_suffix(".tmp")
            replacement.write_bytes(original)
            replacement.chmod(target.stat().st_mode)
            replacement.replace(target)
            os.utime(target, ns=(1_000_000_000 + offset, 2_000_000_000 + offset))
            ensure_thread_skill_projection(env.storage, "thread-view-drift", {"alpha"})
    assert not rebuild.called


def test_thread_projection_rebuilds_when_a_source_skill_changes(projection_env) -> None:
    from deerflow.skills import projection as projection_module

    env = projection_env
    _write_skill(env.skills_root / "public", "alpha", "v1")
    allowed = {"alpha"}
    ensure_thread_skill_projection(env.storage, "thread-source-change", allowed)

    _write_skill(env.skills_root / "public", "alpha", "a longer replacement body")

    with patch.object(
        projection_module,
        "_rebuild_thread_locked",
        wraps=projection_module._rebuild_thread_locked,
    ) as rebuild:
        ensure_thread_skill_projection(env.storage, "thread-source-change", allowed)

    assert rebuild.called


@pytest.mark.parametrize("category", ["public", "custom", "legacy", "integrations"])
def test_thread_view_instruction_tampering_is_repaired(projection_env, category) -> None:
    env = projection_env
    roots = {
        "public": env.skills_root / "public",
        "custom": env.storage.get_user_custom_root(),
        "legacy": env.skills_root / "custom",
        "integrations": env.paths.integration_skills_dir() / "provider",
    }
    source = _write_skill(roots[category], "alpha")
    projected = ensure_thread_skill_projection(env.storage, "thread-tamper", {"alpha"})
    relative = Path("provider/alpha/SKILL.md") if category == "integrations" else Path("alpha/SKILL.md")
    target = getattr(projected, category) / relative
    target.write_text("MUTATED\n", encoding="utf-8")

    ensure_thread_skill_projection(env.storage, "thread-tamper", {"alpha"})

    assert target.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("damage", ["overwrite", "delete", "inject_file", "inject_directory", "symlink", "fifo", "executable"])
def test_thread_view_support_tampering_is_repaired(projection_env, damage) -> None:
    env = projection_env
    source = _write_skill(env.skills_root / "public", "alpha").parent
    (source / "run.py").write_text("print('original')\n", encoding="utf-8")
    (source / "run.py").chmod(0o755)
    projected = ensure_thread_skill_projection(env.storage, "thread-support-tamper", {"alpha"})
    package = projected.public / "alpha"
    target = package / "run.py"
    external = env.root / "external.txt"
    external.write_text("outside the projection", encoding="utf-8")
    if damage == "overwrite":
        metadata = target.stat()
        target.write_text("print('modified')\n", encoding="utf-8")
        os.utime(target, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
    elif damage == "delete":
        target.unlink()
    elif damage == "inject_file":
        (package / "injected.txt").write_text("injected", encoding="utf-8")
    elif damage == "inject_directory":
        (package / "injected").mkdir()
    elif damage == "symlink":
        target.unlink()
        try:
            target.symlink_to(external)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink creation requires SeCreateSymbolicLinkPrivilege")
            raise
    elif damage == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFOs require POSIX")
        target.unlink()
        os.mkfifo(target)
    elif damage == "executable":
        if os.name == "nt":
            pytest.skip("Windows chmod does not expose POSIX executable bits")
        target.chmod(0o644)

    ensure_thread_skill_projection(env.storage, "thread-support-tamper", {"alpha"})

    assert not target.is_symlink()
    assert target.is_file()
    assert target.read_bytes() == (source / "run.py").read_bytes()
    assert sorted(path.name for path in package.iterdir()) == ["SKILL.md", "run.py"]
    if os.name != "nt":
        assert target.stat().st_mode & 0o111 == 0o111
    assert external.read_text(encoding="utf-8") == "outside the projection"


def test_thread_projection_upgrades_metadata_only_manifest(projection_env) -> None:
    env = projection_env
    source = _write_skill(env.skills_root / "public", "alpha")
    projected = ensure_thread_skill_projection(env.storage, "thread-old-manifest", {"alpha"})
    target = projected.public / "alpha" / "SKILL.md"
    manifest_path = projected.public.parent / ".projection-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["view_signature"] = "old-metadata-only-signature"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    target.write_text("MUTATED\n", encoding="utf-8")

    ensure_thread_skill_projection(env.storage, "thread-old-manifest", {"alpha"})

    assert target.read_bytes() == source.read_bytes()


def test_undecodable_manifest_is_treated_as_missing(tmp_path: Path) -> None:
    """A manifest we cannot decode must not stop the projection from being rebuilt."""
    from deerflow.skills.projection import _read_manifest

    (tmp_path / ".projection-manifest.json").write_bytes(b"\xff\xfe")

    assert _read_manifest(tmp_path) is None


def test_undecodable_skill_states_file_is_treated_as_empty(projection_env) -> None:
    """An undecodable states file reads as 'no overrides', not as a crash."""
    state_file = projection_env.paths.user_skills_dir("alice") / "_skill_states.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_bytes(b"\xff\xfe")

    assert projection_env.storage._read_skill_states() == {}


@pytest.fixture
def projection_locks(monkeypatch):
    locks = {}
    monkeypatch.setattr(projection, "_process_locks", locks)
    return locks


def test_completed_thread_projections_reclaim_idle_locks(projection_env, projection_locks):
    for index in range(4):
        paths = ensure_thread_skill_projection(projection_env.storage, f"thread-{index}", set())
        assert paths is not None and paths.public.is_dir()
    assert not projection_locks


def test_waiter_and_late_arrival_share_the_same_projection_lock(tmp_path, projection_locks):
    root = tmp_path / "view"
    waiting, retry_waiter, waiter_blocked_again = Event(), Event(), Event()
    late_holding, release_late = Event(), Event()

    def check_waiter():
        if not waiting.is_set():
            waiting.set()
            assert retry_waiter.wait(5)
        else:
            waiter_blocked_again.set()

    def waiter():
        with projection._projection_lock(root, check=check_waiter):
            assert not late_holding.is_set()

    def late_arrival():
        with projection._projection_lock(root):
            late_holding.set()
            try:
                assert release_late.wait(5)
            finally:
                late_holding.clear()

    with ThreadPoolExecutor(max_workers=2) as executor:
        try:
            with projection._projection_lock(root):
                (entry,) = projection_locks.values()
                queued = executor.submit(waiter)
                assert waiting.wait(5)

            late = executor.submit(late_arrival)
            assert late_holding.wait(5)
            (late_entry,) = projection_locks.values()
            assert late_entry is entry
            retry_waiter.set()
            assert waiter_blocked_again.wait(5)
        finally:
            retry_waiter.set()
            release_late.set()
        queued.result(timeout=5)
        late.result(timeout=5)
    assert not projection_locks


def test_nested_projection_lock_keeps_entry_until_outer_exit(tmp_path, projection_locks):
    root = tmp_path / "view"
    with projection._projection_lock(root):
        (entry,) = projection_locks.values()
        with projection._projection_lock(root, timeout=0):
            (nested_entry,) = projection_locks.values()
            assert nested_entry is entry
        (remaining_entry,) = projection_locks.values()
        assert remaining_entry is entry
    assert not projection_locks


@pytest.mark.parametrize("abort_wait", [False, True], ids=["timeout", "check-error"])
def test_projection_lock_reclaims_entry_after_failed_wait(tmp_path, projection_locks, abort_wait):
    root = tmp_path / "view"
    checked = Event()

    def check():
        checked.set()
        if abort_wait:
            raise RuntimeError("stop waiting")

    def waiter():
        with projection._projection_lock(root, timeout=0, check=check):
            pytest.fail("waiter entered while the lock was held")

    with ThreadPoolExecutor(max_workers=1) as executor:
        with projection._projection_lock(root):
            future = executor.submit(waiter)
            expected = RuntimeError if abort_wait else TimeoutError
            with pytest.raises(expected, match="stop waiting" if abort_wait else "Skill projection lock timeout"):
                future.result(timeout=5)
            assert checked.is_set()
    assert not projection_locks


def test_projection_lock_reclaims_entry_when_body_raises(tmp_path, projection_locks):
    with pytest.raises(RuntimeError, match="projection failed"):
        with projection._projection_lock(tmp_path / "view"):
            raise RuntimeError("projection failed")
    assert not projection_locks


def test_distinct_projection_paths_can_hold_locks_in_parallel(tmp_path, projection_locks):
    both_holding = Barrier(2, timeout=5)

    def acquire(root):
        with projection._projection_lock(root):
            both_holding.wait()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(acquire, tmp_path / "first")
        second = executor.submit(acquire, tmp_path / "second")
        first.result(timeout=10)
        second.result(timeout=10)
    assert not projection_locks


def _published_view(env, thread_id: str, allowed: set[str]):
    paths = ensure_thread_skill_projection(env.storage, thread_id, allowed)
    names, revision = projection.read_published_thread_skill_view(paths, allowed)
    assert revision is not None
    return paths, revision


def _pin(env, thread_id, revision, skills, *, owner="item-1:worker", ttl=60, preserves=lambda _signature: True):
    return projection.pin_thread_skill_view(env.storage, thread_id, revision, skills=skills, owner=owner, holder="batch b-1", ttl_seconds=ttl, preserves=preserves)


def test_pin_requires_the_published_revision_its_exact_skills_and_the_provider(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _write_skill(env.skills_root / "public", "beta")
    _, revision = _published_view(env, "thread-pin", {"alpha"})

    assert _pin(env, "thread-pin", revision, ("alpha", "beta")) is None
    wrong = projection.ThreadSkillViewRevision(revision.policy, revision.source_signature, "0" * 64)
    assert _pin(env, "thread-pin", wrong, ("alpha",)) is None
    assert _pin(env, "thread-missing", revision, ("alpha",)) is None
    asked = []
    assert _pin(env, "thread-pin", revision, ("alpha",), preserves=lambda signature: asked.append(signature) or False) is None
    assert asked == [revision.view_signature]

    pin = _pin(env, "thread-pin", revision, ("alpha",))
    assert pin is not None
    assert pin.skills == ("alpha",)


def test_pin_after_a_catalog_change_checks_only_that_its_skills_were_not_revoked(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _, revision = _published_view(env, "thread-source", {"alpha"})
    first = _pin(env, "thread-source", revision, ("alpha",), owner="item-1:worker")
    assert first is not None

    # The rule refresh applies: an edit waits for the pins, so a later item of
    # the same batch still gets the view the first one shares.
    _write_skill(env.skills_root / "public", "alpha", marker="v2")
    assert first.refresh() is True
    assert _pin(env, "thread-source", revision, ("alpha",), owner="item-2:worker") is not None

    env.extensions.skills["alpha"] = SkillStateConfig(enabled=False)
    assert _pin(env, "thread-source", revision, ("alpha",), owner="item-3:worker") is None


def test_pin_is_refused_after_the_view_was_edited(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    paths, revision = _published_view(env, "thread-edit", {"alpha"})

    (paths.public / "alpha" / "SKILL.md").write_text(_skill_content("alpha", "edited"), encoding="utf-8")

    assert _pin(env, "thread-edit", revision, ("alpha",)) is None


def test_pinned_view_blocks_rebuilds_until_released(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _write_skill(env.skills_root / "public", "beta")
    paths, revision = _published_view(env, "thread-hold", {"alpha"})
    first = _pin(env, "thread-hold", revision, ("alpha",), owner="item-1:worker")
    second = _pin(env, "thread-hold", revision, ("alpha",), owner="item-2:worker")
    assert first is not None and second is not None

    # The same policy finds the view fresh and does not need to rebuild it.
    assert ensure_thread_skill_projection(env.storage, "thread-hold", {"alpha"}) == paths
    with pytest.raises(projection.SkillViewPinnedError, match=r"2 pin\(s\) of batch b-1"):
        ensure_thread_skill_projection(env.storage, "thread-hold", {"alpha", "beta"})
    with pytest.raises(projection.SkillViewPinnedError):
        ensure_thread_skill_projection(env.storage, "thread-hold", None)
    assert projection.thread_projection_skill_names(paths) == {"alpha"}
    assert projection.read_published_thread_skill_view(paths, {"alpha"}) == ({"alpha"}, revision)

    first.release()
    with pytest.raises(projection.SkillViewPinnedError, match=r"1 pin\(s\)"):
        ensure_thread_skill_projection(env.storage, "thread-hold", {"alpha", "beta"})
    second.release()
    ensure_thread_skill_projection(env.storage, "thread-hold", {"alpha", "beta"})
    assert projection.thread_projection_skill_names(paths) == {"alpha", "beta"}
    assert second.refresh() is False


def test_a_run_of_the_pinned_policy_keeps_the_pinned_view_after_catalog_changes(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    paths, revision = _published_view(env, "thread-same", {"alpha"})
    pin = _pin(env, "thread-same", revision, ("alpha",))
    assert pin is not None

    # Edits to its own and to other skills wait for the pin; the same Agent
    # keeps working on the view its batch items share.
    _write_skill(env.skills_root / "public", "alpha", marker="v2")
    _write_skill(env.skills_root / "public", "beta")
    assert ensure_thread_skill_projection(env.storage, "thread-same", {"alpha"}) == paths
    assert "v2" not in (paths.public / "alpha" / "SKILL.md").read_text(encoding="utf-8")
    assert projection.read_published_thread_skill_view(paths, {"alpha"}) == ({"alpha"}, revision)
    with pytest.raises(projection.SkillViewPinnedError, match="batch b-1"):
        ensure_thread_skill_projection(env.storage, "thread-same", {"alpha", "beta"})

    # A pin without its revision, such as a damaged one, keeps blocking.
    legacy = projection._pins_dir(paths.public.parent) / "legacy.json"
    legacy.write_text(json.dumps({"holder": "batch b-0", "expires_at": projection._now() + 60}), encoding="utf-8")
    with pytest.raises(projection.SkillViewPinnedError, match="batch b-0"):
        ensure_thread_skill_projection(env.storage, "thread-same", {"alpha"})
    legacy.unlink()

    # Once a pinned skill is revoked, no run keeps the pinned view.
    env.extensions.skills["alpha"] = SkillStateConfig(enabled=False)
    with pytest.raises(projection.SkillViewPinnedError):
        ensure_thread_skill_projection(env.storage, "thread-same", {"alpha"})
    env.extensions.skills["alpha"] = SkillStateConfig(enabled=True)

    pin.release()
    ensure_thread_skill_projection(env.storage, "thread-same", {"alpha"})
    assert "v2" in (paths.public / "alpha" / "SKILL.md").read_text(encoding="utf-8")


def test_a_pin_released_during_its_refresh_is_not_rewritten(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    paths, revision = _published_view(env, "thread-released", {"alpha"})
    pin = _pin(env, "thread-released", revision, ("alpha",))
    assert pin is not None
    enabled_names = projection._enabled_policy_skill_names

    def release_meanwhile(*args, **kwargs):
        # The worker releases the pin while the heartbeat's refresh runs.
        pin.release()
        return enabled_names(*args, **kwargs)

    monkeypatch.setattr(projection, "_enabled_policy_skill_names", release_meanwhile)

    assert pin.refresh() is False
    assert list(projection._pins_dir(paths.public.parent).glob("*.json")) == []


def test_pinned_view_is_kept_when_its_freshness_check_fails(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    paths, revision = _published_view(env, "thread-broken", {"alpha"})
    assert _pin(env, "thread-broken", revision, ("alpha",)) is not None

    def broken(*_args, **_kwargs):
        raise ValueError("Projected skill file changed type")

    monkeypatch.setattr(projection, "_thread_projection_is_fresh", broken)
    # The run fails with the error itself; the pinned view is not cleared.
    with pytest.raises(ValueError, match="changed type"):
        ensure_thread_skill_projection(env.storage, "thread-broken", {"alpha"})

    assert projection.thread_projection_skill_names(paths) == {"alpha"}


def test_expired_and_malformed_pins_do_not_block(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _write_skill(env.skills_root / "public", "beta")
    paths, revision = _published_view(env, "thread-expire", {"alpha"})
    pin = _pin(env, "thread-expire", revision, ("alpha",), ttl=30)
    assert pin is not None
    pins_dir = projection._pins_dir(paths.public.parent)
    (pins_dir / "corrupt.json").write_text("{", encoding="utf-8")

    now = projection._now()
    monkeypatch.setattr(projection, "_now", lambda: now + 31)
    ensure_thread_skill_projection(env.storage, "thread-expire", {"alpha", "beta"})

    assert list(pins_dir.glob("*.json")) == []
    assert pin.refresh() is False


def test_a_pin_that_cannot_be_read_still_blocks_rebuilds(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _write_skill(env.skills_root / "public", "beta")
    paths, _ = _published_view(env, "thread-unreadable", {"alpha"})
    unreadable = projection._pins_dir(paths.public.parent) / "unreadable.json"
    unreadable.mkdir(parents=True)  # reading it raises an OSError, not bad content

    with pytest.raises(projection.SkillViewPinnedError, match=r"an unreadable pin \(.*unreadable\.json\)"):
        ensure_thread_skill_projection(env.storage, "thread-unreadable", {"alpha", "beta"})
    assert unreadable.is_dir()
    assert projection.thread_projection_skill_names(paths) == {"alpha"}


def test_refresh_extends_a_pin_on_an_unchanged_view(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _write_skill(env.skills_root / "public", "beta")
    _, revision = _published_view(env, "thread-refresh", {"alpha"})
    pin = _pin(env, "thread-refresh", revision, ("alpha",), ttl=30)
    assert pin is not None
    first_expiry = pin.expires_at

    now = projection._now()
    monkeypatch.setattr(projection, "_now", lambda: now + 20)
    assert pin.refresh() is True
    assert pin.expires_at > first_expiry

    # 40s after pinning, the original pin would have expired; the refresh holds it.
    monkeypatch.setattr(projection, "_now", lambda: now + 40)
    with pytest.raises(projection.SkillViewPinnedError):
        ensure_thread_skill_projection(env.storage, "thread-refresh", {"alpha", "beta"})


def test_refresh_does_not_revive_an_expired_pin(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    paths, revision = _published_view(env, "thread-lapsed", {"alpha"})
    pin = _pin(env, "thread-lapsed", revision, ("alpha",), ttl=30)
    assert pin is not None
    expiry = pin.expires_at

    # A stalled heartbeat resumes after expiry; the pin file and the view are unchanged.
    monkeypatch.setattr(projection, "_now", lambda: expiry + 1)
    assert pin.is_live() is False
    assert projection._pin_path(paths.public.parent, "item-1:worker").is_file()
    assert pin.refresh() is False
    assert pin.expires_at == expiry


def test_refresh_fails_once_a_pinned_skill_is_revoked(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _write_skill(env.skills_root / "public", "beta")
    _, revision = _published_view(env, "thread-revoke", {"alpha"})
    pin = _pin(env, "thread-revoke", revision, ("alpha",))
    assert pin is not None

    # Other catalog changes wait for the pin; the item keeps its verified view.
    _write_skill(env.skills_root / "public", "beta", marker="v2")
    _write_skill(env.skills_root / "public", "alpha", marker="v2")
    assert pin.refresh() is True

    env.extensions.skills["alpha"] = SkillStateConfig(enabled=False)
    assert pin.refresh() is False


def test_refresh_that_raises_keeps_the_pin_only_until_it_expires(projection_env, monkeypatch) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    _, revision = _published_view(env, "thread-raise", {"alpha"})
    pin = _pin(env, "thread-raise", revision, ("alpha",), ttl=30)
    assert pin is not None

    def broken(*_args, **_kwargs):
        raise ValueError("catalog unavailable")

    monkeypatch.setattr(projection, "_enabled_policy_skill_names", broken)
    assert pin.refresh() is True
    now = projection._now()
    monkeypatch.setattr(projection, "_now", lambda: now + 31)
    assert pin.refresh() is False


def test_pins_live_outside_the_published_scope(projection_env) -> None:
    env = projection_env
    _write_skill(env.skills_root / "public", "alpha")
    paths, revision = _published_view(env, "thread-outside", {"alpha"})
    scope_root = paths.public.parent
    before = sorted(path.relative_to(scope_root) for path in scope_root.rglob("*"))

    assert _pin(env, "thread-outside", revision, ("alpha",)) is not None

    # Providers mount or upload the scope root; a pin adds nothing to it.
    assert sorted(path.relative_to(scope_root) for path in scope_root.rglob("*")) == before
    assert list(projection._pins_dir(scope_root).glob("*.json"))
    assert ensure_thread_skill_projection(env.storage, "thread-outside", {"alpha"}) == paths


@pytest.mark.anyio
async def test_batch_item_shares_the_lead_view_only_while_it_holds_a_pin_on_it(projection_env, monkeypatch) -> None:
    import importlib
    import sys

    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    from deerflow import subagents
    from deerflow.agents.lead_agent.agent import build_middlewares
    from deerflow.agents.middlewares.thread_data_middleware import ThreadDataMiddleware
    from deerflow.agents.middlewares.tool_error_handling_middleware import ToolErrorHandlingMiddleware
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from deerflow.config.sandbox_config import SandboxConfig
    from deerflow.sandbox.exceptions import SandboxRuntimeError
    from deerflow.sandbox.local.local_sandbox_provider import LocalSandboxProvider
    from deerflow.sandbox.middleware import SandboxMiddleware
    from deerflow.sandbox.sandbox_provider import reset_sandbox_provider, set_sandbox_provider
    from deerflow.sandbox.skill_view import SHARED_THREAD_SKILL_VIEW_KEY, SHARED_THREAD_SKILL_VIEW_REVISION_KEY
    from deerflow.sandbox.tools import read_file_tool
    from deerflow.skills.projection import SkillViewPinnedError
    from deerflow.subagents.batch_service import pin_parent_sandbox_skill_view
    from deerflow.subagents.config import SubagentConfig

    monkeypatch.setattr(subagents, "executor", None, raising=False)
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor_module = importlib.import_module("deerflow.subagents.executor")

    class ReadModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    class RemoteWorkspaceProvider(LocalSandboxProvider):
        # Like copy-based providers, it cannot give a subagent a separate skill
        # view; like OpenSandbox, it can vouch for the revision it shows.
        uses_thread_data_mounts = False
        supports_skill_view_pinning = True
        preserves = True

        def can_preserve_skill_view(self, thread_id, *, user_id, view_signature):
            return self.preserves

    app_config = AppConfig(
        models=[ModelConfig(name="test-model", use="langchain_openai:ChatOpenAI", model="test-model")],
        sandbox=SandboxConfig(use="deerflow.sandbox.local:LocalSandboxProvider", allow_host_bash=False),
    )
    app_config.authorization.enabled = False
    app_config.skills.path = str(projection_env.skills_root)
    _write_skill(projection_env.skills_root / "public", "my-skill")
    _write_skill(projection_env.skills_root / "public", "other-skill")

    thread_id, user_id = "thread-batch", "alice"
    projection_env.paths.ensure_thread_dirs(thread_id, user_id=user_id)
    (projection_env.paths.sandbox_work_dir(thread_id, user_id=user_id) / "handoff.txt").write_text("shared workspace contents", encoding="utf-8")
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.sandbox.security.get_app_config", lambda: app_config)
    monkeypatch.setattr("deerflow.agents.middlewares.thread_data_middleware.get_paths", lambda: projection_env.paths)
    monkeypatch.setattr("deerflow.skills.storage.get_or_new_user_skill_storage", lambda *_args, **_kwargs: projection_env.storage)
    provider = RemoteWorkspaceProvider()
    set_sandbox_provider(provider)

    def make_model(**_kwargs):
        return ReadModel(
            responses=[
                AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": "/mnt/user-data/workspace/handoff.txt"}, "id": "handoff"}]),
                AIMessage(content="Done"),
            ]
        )

    async def run(agent, state, *, is_subagent):
        context = {"thread_id": thread_id, "user_id": user_id, "is_subagent": is_subagent}
        result = await agent.ainvoke(state, config={"recursion_limit": 100}, context=context)
        read = next(message for message in result["messages"] if isinstance(message, ToolMessage))
        return read, context.get(SHARED_THREAD_SKILL_VIEW_KEY), context.get(SHARED_THREAD_SKILL_VIEW_REVISION_KEY)

    async def lead(available_skills):
        middlewares = build_middlewares({"configurable": {"subagent_enabled": True}}, model_name=None, available_skills=available_skills, app_config=app_config, user_id=user_id)
        agent = create_agent(
            model=make_model(),
            tools=[read_file_tool],
            middleware=[m for m in middlewares if isinstance(m, (ThreadDataMiddleware, SandboxMiddleware, ToolErrorHandlingMiddleware))],
        )
        return await run(agent, {"messages": [HumanMessage(content="Read the handoff.")]}, is_subagent=False)

    async def batch_item(recorded_view, owner):
        # What the durable worker builds: no sandbox state, only the pinned view.
        pin = pin_parent_sandbox_skill_view(recorded_view, item_skills=["my-skill"], thread_id=thread_id, user_id=user_id, app_config=app_config, owner=owner, holder="batch b-1", ttl_seconds=60)
        executor = executor_module.SubagentExecutor(
            config=SubagentConfig(name="worker", description="Read the handoff.", model="test-model", skills=["my-skill"]),
            tools=[read_file_tool],
            app_config=app_config,
            thread_id=thread_id,
            user_id=user_id,
            parent_sandbox_skills=pin.skills if pin is not None else None,
        )
        state, tools, deferred = await executor._build_initial_state("Read the handoff.")
        read, _, _ = await run(await executor._create_agent(tools=tools, deferred_setup=deferred), state, is_subagent=True)
        return pin, read, executor.shares_parent_sandbox_view

    monkeypatch.setattr(executor_module, "create_chat_model", make_model)
    try:
        lead_read, lead_view, lead_revision = await lead({"my-skill"})
        assert lead_read.status == "success"
        assert lead_view == ("my-skill",)
        assert lead_revision is not None and lead_revision.policy == ("my-skill",)
        recorded = {"skills": list(lead_view), "revision": lead_revision.to_json()}

        pin, read, shares = await batch_item(recorded, "item-1")
        assert pin is not None and pin.skills == ("my-skill",)
        assert shares is True
        assert read.status == "success"
        assert read.content == "shared workspace contents"

        # While the item holds the pin, a run with the same view still works,
        # and a run that would rebuild the view fails instead of changing it.
        assert (await lead({"my-skill"}))[0].status == "success"
        with pytest.raises(SandboxRuntimeError, match="batch b-1") as pinned:
            await lead({"my-skill", "other-skill"})
        assert isinstance(pinned.value.__cause__, SkillViewPinnedError)
        assert projection.thread_projection_skill_names(projection.get_thread_skill_projection_paths(projection_env.storage, thread_id)) == {"my-skill"}
        pin.release()

        # A provider that cannot vouch for its copy keeps the item on its own view.
        provider.preserves = False
        pin, read, _ = await batch_item(recorded, "item-4")
        assert pin is None
        assert read.status == "error"
        provider.preserves = True

        # Without a recorded view the item needs its own skill view, which this provider cannot give.
        pin, read, _ = await batch_item(None, "item-2")
        assert pin is None
        assert read.status == "error"
        assert "cannot share the thread workspace" in str(read.content)

        # Once released, a later lead run rebuilds the view: the recorded revision is stale.
        await lead({"my-skill", "other-skill"})
        pin, read, _ = await batch_item(recorded, "item-3")
        assert pin is None
        assert read.status == "error"

        # A provider that cannot pin views records no revision, and its items never pin.
        provider.supports_skill_view_pinning = False
        _, view, revision = await lead({"my-skill"})
        assert view == ("my-skill",)
        assert revision is None
        recorded = {"skills": list(lead_view), "revision": lead_revision.to_json()}
        assert (await batch_item(recorded, "item-5"))[0] is None
    finally:
        reset_sandbox_provider()
