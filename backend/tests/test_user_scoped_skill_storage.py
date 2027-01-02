"""Tests for UserScopedSkillStorage: per-user isolation, fallback, and path safety."""

from __future__ import annotations

import json
import logging
import os
import stat
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from support.symlinks import symlink_or_skip

from deerflow.config.paths import Paths
from deerflow.skills.installer import SkillSecurityScanError
from deerflow.skills.security_scanner import ScanResult
from deerflow.skills.storage import get_or_new_user_skill_storage, reset_skill_storage, reset_user_skill_storage, user_should_see_legacy_skills
from deerflow.skills.storage.local_skill_storage import LocalSkillStorage
from deerflow.skills.storage.user_scoped_skill_storage import UserScopedSkillStorage
from deerflow.skills.types import SkillCategory


def _skill_content(name: str, description: str = "Demo skill") -> str:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n"


@pytest.fixture(autouse=True)
def _reset_storages():
    """Reset all skill storage caches between tests."""
    reset_skill_storage()
    yield
    reset_skill_storage()


@pytest.fixture
def base_dir(tmp_path: Path) -> Path:
    """Provide a temp directory as the DeerFlow base_dir."""
    return tmp_path


@pytest.fixture
def paths(base_dir: Path) -> Paths:
    return Paths(base_dir=base_dir)


@pytest.fixture
def skills_root(base_dir: Path) -> Path:
    """Create the global skills root directory with public/ and custom/ subdirs."""
    root = base_dir / "skills"
    root.mkdir()
    (root / "public").mkdir()
    (root / "custom").mkdir()
    return root


@pytest.fixture
def config(skills_root):
    """Minimal app_config-like namespace for storage construction."""
    from types import SimpleNamespace

    return SimpleNamespace(
        skills=SimpleNamespace(
            get_skills_path=lambda: skills_root,
            container_path="/mnt/skills",
            use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage",
        ),
    )


@pytest.fixture
def user_storage(base_dir: Path, skills_root, config) -> UserScopedSkillStorage:
    """Create a UserScopedSkillStorage for user 'test-user'."""
    with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
        with patch("deerflow.config.paths._paths", None):
            storage = UserScopedSkillStorage("test-user", host_path=str(skills_root), app_config=config)
    return storage


class TestPathRedirection:
    """Custom skill paths are redirected to per-user directories."""

    def test_custom_skill_dir_is_user_scoped(self, user_storage: UserScopedSkillStorage, base_dir: Path):
        expected = base_dir / "users" / "test-user" / "skills" / "custom" / "demo-skill"
        assert user_storage.get_custom_skill_dir("demo-skill") == expected

    def test_custom_skill_file_is_user_scoped(self, user_storage: UserScopedSkillStorage, base_dir: Path):
        expected = base_dir / "users" / "test-user" / "skills" / "custom" / "demo-skill" / "SKILL.md"
        assert user_storage.get_custom_skill_file("demo-skill") == expected

    def test_history_file_is_user_scoped(self, user_storage: UserScopedSkillStorage, base_dir: Path):
        expected = base_dir / "users" / "test-user" / "skills" / "custom" / ".history" / "demo-skill.jsonl"
        assert user_storage.get_skill_history_file("demo-skill") == expected

    def test_public_skill_paths_still_use_global_root(self, user_storage: UserScopedSkillStorage, skills_root: Path):
        assert user_storage.get_skills_root_path() == skills_root

    def test_managed_integration_skill_paths_use_global_root(self, user_storage: UserScopedSkillStorage, base_dir: Path):
        assert user_storage.get_integrations_root() == base_dir / "integrations" / "skills"

    def test_user_integrations_root_is_compatibility_alias(self, user_storage: UserScopedSkillStorage):
        assert user_storage.get_user_integrations_root() == user_storage.get_integrations_root()

    def test_user_id_property(self, user_storage: UserScopedSkillStorage):
        assert user_storage.user_id == "test-user"


class TestFactoryContainerPath:
    """get_or_new_user_skill_storage must mount skills at the configured root,
    same as the public-storage factory."""

    def test_factory_honors_configured_container_path(self, base_dir: Path, skills_root: Path, config):
        config.skills.container_path = "/custom/skills/root"
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                storage = get_or_new_user_skill_storage("test-user", app_config=config)
        assert storage.get_container_root() == "/custom/skills/root"

    def test_factory_explicit_container_path_wins(self, base_dir: Path, skills_root: Path, config):
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                storage = get_or_new_user_skill_storage("test-user", app_config=config, container_path="/explicit/root")
        assert storage.get_container_root() == "/explicit/root"

    def test_legacy_visibility_kwargs_branch_seeds_container_path(self, config):
        """user_should_see_legacy_skills must not fall back to the default root
        when a caller passes kwargs while a custom root is configured."""
        config.skills.container_path = "/custom/skills/root"
        with patch("deerflow.skills.storage.UserScopedSkillStorage") as mock_storage_cls:
            mock_storage_cls.return_value.load_skills.return_value = []
            assert user_should_see_legacy_skills("test-user", app_config=config) is False
        assert mock_storage_cls.call_args.kwargs["container_path"] == "/custom/skills/root"


class TestWriteAndRead:
    """Writes go to user dir, reads from user dir when present."""

    def test_write_creates_file_in_user_dir(self, user_storage: UserScopedSkillStorage, base_dir: Path):
        user_storage.write_custom_skill("demo-skill", "SKILL.md", _skill_content("demo-skill"))
        user_file = base_dir / "users" / "test-user" / "skills" / "custom" / "demo-skill" / "SKILL.md"
        assert user_file.exists()
        assert user_file.read_text(encoding="utf-8") == _skill_content("demo-skill")

    def test_write_does_not_create_in_global_custom(self, user_storage: UserScopedSkillStorage, skills_root: Path, base_dir: Path):
        user_storage.write_custom_skill("demo-skill", "SKILL.md", _skill_content("demo-skill"))
        global_file = skills_root / "custom" / "demo-skill" / "SKILL.md"
        assert not global_file.exists()

    def test_read_from_user_dir(self, user_storage: UserScopedSkillStorage, base_dir: Path):
        user_storage.write_custom_skill("demo-skill", "SKILL.md", _skill_content("demo-skill"))
        content = user_storage.read_custom_skill("demo-skill")
        assert "demo-skill" in content

    def test_read_not_found_raises(self, user_storage: UserScopedSkillStorage):
        with pytest.raises(FileNotFoundError):
            user_storage.read_custom_skill("nonexistent")

    def test_write_makes_path_sandbox_readable(self, user_storage: UserScopedSkillStorage, base_dir: Path):
        user_storage.write_custom_skill("demo-skill", "references/ref.md", "# ref")
        skill_dir = base_dir / "users" / "test-user" / "skills" / "custom" / "demo-skill"
        ref_dir = skill_dir / "references"
        assert stat.S_IMODE(skill_dir.stat().st_mode) & 0o055 == 0o055
        assert stat.S_IMODE(ref_dir.stat().st_mode) & 0o055 == 0o055


class TestSkillLoading:
    """Public skills from global, custom from user dir + fallback."""

    def test_public_skills_loaded_from_global(self, user_storage: UserScopedSkillStorage, skills_root: Path):
        public_dir = skills_root / "public" / "deep-research"
        public_dir.mkdir(parents=True)
        (public_dir / "SKILL.md").write_text(_skill_content("deep-research"), encoding="utf-8")

        skills = user_storage.load_skills(enabled_only=False)
        public_skills = [s for s in skills if s.category == SkillCategory.PUBLIC]
        assert len(public_skills) == 1
        assert public_skills[0].name == "deep-research"

    def test_managed_integration_skills_are_global_but_enabled_per_user(self, base_dir: Path, skills_root: Path, config):
        integration_dir = base_dir / "integrations" / "skills" / "lark-cli" / "lark-doc"
        integration_dir.mkdir(parents=True)
        (integration_dir / "SKILL.md").write_text(_skill_content("lark-doc"), encoding="utf-8")

        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            alice = UserScopedSkillStorage("alice", host_path=str(skills_root), app_config=config)
            bob = UserScopedSkillStorage("bob", host_path=str(skills_root), app_config=config)

        alice.set_skill_enabled_state("lark-doc", False)

        alice_skill = next(skill for skill in alice.load_skills(enabled_only=False) if skill.name == "lark-doc")
        bob_skill = next(skill for skill in bob.load_skills(enabled_only=False) if skill.name == "lark-doc")
        assert alice_skill.category == SkillCategory.INTEGRATION
        assert alice_skill.skill_file == integration_dir / "SKILL.md"
        assert alice_skill.enabled is False
        assert bob_skill.enabled is True

    @pytest.mark.parametrize("nested_name", ["fixture-example", "public-skill"])
    def test_integration_skill_package_children_are_not_registered(self, user_storage: UserScopedSkillStorage, skills_root: Path, nested_name: str):
        public_dir = skills_root / "public" / "public-skill"
        public_dir.mkdir(parents=True)
        (public_dir / "SKILL.md").write_text(_skill_content("public-skill", "Public version"), encoding="utf-8")

        provider_dir = user_storage.get_integrations_root() / "lark-cli"
        package_dir = provider_dir / "lark-doc"
        fixture_dir = package_dir / "evals" / "fixtures" / "example"
        fixture_dir.mkdir(parents=True)
        (package_dir / "SKILL.md").write_text(_skill_content("lark-doc"), encoding="utf-8")
        (fixture_dir / "SKILL.md").write_text(_skill_content(nested_name, "Support data"), encoding="utf-8")

        sibling_dir = provider_dir / "tools" / "lark-sheet"
        sibling_dir.mkdir(parents=True)
        (sibling_dir / "SKILL.md").write_text(_skill_content("lark-sheet"), encoding="utf-8")

        by_name = {skill.name: skill for skill in user_storage.load_skills(enabled_only=False)}

        assert set(by_name) == {"public-skill", "lark-doc", "lark-sheet"}
        assert by_name["public-skill"].category == SkillCategory.PUBLIC
        assert by_name["public-skill"].description == "Public version"
        assert by_name["lark-doc"].category == SkillCategory.INTEGRATION
        assert by_name["lark-doc"].get_container_file_path() == "/mnt/skills/integrations/lark-cli/lark-doc/SKILL.md"
        assert by_name["lark-sheet"].get_container_file_path() == "/mnt/skills/integrations/lark-cli/tools/lark-sheet/SKILL.md"

    def test_public_skill_package_children_are_not_registered(self, user_storage: UserScopedSkillStorage, skills_root: Path):
        public_dir = skills_root / "public" / "reviewer"
        fixture_dir = public_dir / "evals" / "fixtures" / "injection"
        fixture_dir.mkdir(parents=True)
        (public_dir / "SKILL.md").write_text(_skill_content("reviewer"), encoding="utf-8")
        (fixture_dir / "SKILL.md").write_text(_skill_content("injection-example"), encoding="utf-8")

        names = {skill.name for skill in user_storage.load_skills(enabled_only=False)}

        assert names == {"reviewer"}

    def test_custom_skills_loaded_from_user_dir(self, user_storage: UserScopedSkillStorage, base_dir: Path):
        user_storage.write_custom_skill("my-skill", "SKILL.md", _skill_content("my-skill"))

        skills = user_storage.load_skills(enabled_only=False)
        custom_skills = [s for s in skills if s.category == SkillCategory.CUSTOM]
        assert len(custom_skills) == 1
        assert custom_skills[0].name == "my-skill"

    def test_fallback_to_global_custom_when_user_dir_empty(self, user_storage: UserScopedSkillStorage, skills_root: Path, base_dir: Path):
        # Put skill in global custom (NOT in user dir)
        global_dir = skills_root / "custom" / "global-skill"
        global_dir.mkdir(parents=True)
        (global_dir / "SKILL.md").write_text(_skill_content("global-skill"), encoding="utf-8")

        # User dir is empty → fallback loads from global custom as LEGACY
        skills = user_storage.load_skills(enabled_only=False)
        legacy_skills = [s for s in skills if s.category == SkillCategory.LEGACY]
        assert len(legacy_skills) == 1
        assert legacy_skills[0].name == "global-skill"

    def test_no_fallback_when_user_dir_has_content(self, user_storage: UserScopedSkillStorage, skills_root: Path, base_dir: Path):
        # Put skill in global custom
        global_dir = skills_root / "custom" / "global-skill"
        global_dir.mkdir(parents=True)
        (global_dir / "SKILL.md").write_text(_skill_content("global-skill"), encoding="utf-8")

        # Also put skill in user custom
        user_storage.write_custom_skill("user-skill", "SKILL.md", _skill_content("user-skill"))

        # User dir has content → no fallback, only user-level skill
        skills = user_storage.load_skills(enabled_only=False)
        custom_skills = [s for s in skills if s.category == SkillCategory.CUSTOM]
        assert len(custom_skills) == 1
        assert custom_skills[0].name == "user-skill"

    def test_mixed_public_and_custom(self, user_storage: UserScopedSkillStorage, skills_root: Path, base_dir: Path):
        # Create public skill
        public_dir = skills_root / "public" / "deep-research"
        public_dir.mkdir(parents=True)
        (public_dir / "SKILL.md").write_text(_skill_content("deep-research"), encoding="utf-8")

        # Create user custom skill
        user_storage.write_custom_skill("my-skill", "SKILL.md", _skill_content("my-skill"))

        skills = user_storage.load_skills(enabled_only=False)
        assert len(skills) == 2
        categories = {s.category for s in skills}
        assert categories == {SkillCategory.PUBLIC, SkillCategory.CUSTOM}


class TestIsolation:
    """Different users must see different custom skills."""

    def test_two_users_isolated(self, base_dir: Path, skills_root, config):
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                storage_a = UserScopedSkillStorage("alice", host_path=str(skills_root), app_config=config)
                storage_b = UserScopedSkillStorage("bob", host_path=str(skills_root), app_config=config)

                storage_a.write_custom_skill("skill-a", "SKILL.md", _skill_content("skill-a"))
                storage_b.write_custom_skill("skill-b", "SKILL.md", _skill_content("skill-b"))

                skills_a = [s for s in storage_a.load_skills(enabled_only=False) if s.category == SkillCategory.CUSTOM]
                skills_b = [s for s in storage_b.load_skills(enabled_only=False) if s.category == SkillCategory.CUSTOM]

                assert len(skills_a) == 1
                assert skills_a[0].name == "skill-a"
                assert len(skills_b) == 1
                assert skills_b[0].name == "skill-b"

    def test_delete_is_isolated(self, base_dir: Path, skills_root, config):
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                storage_a = UserScopedSkillStorage("alice", host_path=str(skills_root), app_config=config)
                storage_b = UserScopedSkillStorage("bob", host_path=str(skills_root), app_config=config)

                storage_a.write_custom_skill("skill-a", "SKILL.md", _skill_content("skill-a"))
                storage_b.write_custom_skill("skill-b", "SKILL.md", _skill_content("skill-b"))

                storage_a.delete_custom_skill("skill-a")

                # Alice has no custom skills, Bob still has theirs
                skills_a = [s for s in storage_a.load_skills(enabled_only=False) if s.category == SkillCategory.CUSTOM]
                skills_b = [s for s in storage_b.load_skills(enabled_only=False) if s.category == SkillCategory.CUSTOM]

                assert len(skills_a) == 0
                assert len(skills_b) == 1


class TestHistoryIsolation:
    """History files are per-user."""

    def test_history_per_user(self, base_dir: Path, skills_root, config):
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                storage_a = UserScopedSkillStorage("alice", host_path=str(skills_root), app_config=config)
                storage_a.write_custom_skill("shared-name", "SKILL.md", _skill_content("shared-name"))

                storage_a.append_history("shared-name", {"action": "create", "author": "alice"})

                history_file_a = base_dir / "users" / "alice" / "skills" / "custom" / ".history" / "shared-name.jsonl"
                assert history_file_a.exists()

    def test_history_does_not_leak_to_global(self, base_dir: Path, skills_root, config):
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                storage = UserScopedSkillStorage("alice", host_path=str(skills_root), app_config=config)
                storage.write_custom_skill("my-skill", "SKILL.md", _skill_content("my-skill"))
                storage.append_history("my-skill", {"action": "create"})

                global_history = skills_root / "custom" / ".history" / "my-skill.jsonl"
                assert not global_history.exists()


class TestPathSafety:
    """UserScopedSkillStorage inherits path-traversal guards from LocalSkillStorage."""

    def test_accepts_skill_files_from_all_allowed_roots(self, user_storage: UserScopedSkillStorage, skills_root: Path, base_dir: Path):
        skill_files = [
            skills_root / "public" / "public-skill" / "SKILL.md",
            base_dir / "users" / "test-user" / "skills" / "custom" / "custom-skill" / "SKILL.md",
            base_dir / "integrations" / "skills" / "lark-cli" / "lark-doc" / "SKILL.md",
        ]
        for skill_file in skill_files:
            skill_file.parent.mkdir(parents=True, exist_ok=True)
            skill_file.write_text(_skill_content(skill_file.parent.name), encoding="utf-8")

        assert [user_storage.validate_skill_file_path(skill_file) for skill_file in skill_files] == [skill_file.resolve() for skill_file in skill_files]

    def test_rejects_skill_file_outside_allowed_roots(self, user_storage: UserScopedSkillStorage, base_dir: Path):
        skill_file = base_dir / "untrusted" / "escaped-skill" / "SKILL.md"
        skill_file.parent.mkdir(parents=True)
        skill_file.write_text(_skill_content("escaped-skill"), encoding="utf-8")

        with pytest.raises(ValueError, match="must stay within"):
            user_storage.validate_skill_file_path(skill_file)

    def test_accepts_external_skill_directory_symlink_but_not_file_symlink(self, user_storage: UserScopedSkillStorage, tmp_path: Path):
        external_file = tmp_path / "external-skills" / "external-skill" / "SKILL.md"
        external_file.parent.mkdir(parents=True)
        external_file.write_text(_skill_content("external-skill"), encoding="utf-8")

        linked_dir = user_storage.get_user_custom_root() / "external-skill"
        linked_file = linked_dir / "SKILL.md"
        linked_dir.parent.mkdir(parents=True)
        try:
            linked_dir.symlink_to(external_file.parent, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink creation requires SeCreateSymbolicLinkPrivilege")
            raise

        assert user_storage.validate_skill_file_path(linked_file) == external_file

        file_link = user_storage.get_user_custom_root() / "file-link" / "SKILL.md"
        file_link.parent.mkdir(parents=True)
        try:
            file_link.symlink_to(external_file)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink creation requires SeCreateSymbolicLinkPrivilege")
            raise
        with pytest.raises(ValueError, match="must stay within"):
            user_storage.validate_skill_file_path(file_link)

    def test_rejects_file_symlink_even_when_target_stays_inside_allowed_root(self, user_storage: UserScopedSkillStorage, tmp_path: Path):
        target_file = user_storage.get_user_custom_root() / "real-skill" / "SKILL.md"
        target_file.parent.mkdir(parents=True)
        target_file.write_text(_skill_content("real-skill"), encoding="utf-8")
        linked_file = user_storage.get_user_custom_root() / "alias-skill" / "SKILL.md"
        linked_file.parent.mkdir(parents=True)
        try:
            linked_file.symlink_to(target_file)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink creation requires SeCreateSymbolicLinkPrivilege")
            raise

        with pytest.raises(ValueError, match="must stay within"):
            user_storage.validate_skill_file_path(linked_file)

    def test_rejects_deeper_and_non_custom_directory_symlinks(self, user_storage: UserScopedSkillStorage, skills_root: Path, tmp_path: Path):
        external_dir = tmp_path / "external-skills" / "nested"
        external_dir.mkdir(parents=True)
        external_file = external_dir / "SKILL.md"
        external_file.write_text(_skill_content("nested-skill"), encoding="utf-8")

        deep_parent = user_storage.get_user_custom_root() / "outer"
        deep_parent.mkdir(parents=True)
        deep_link = deep_parent / "link"
        try:
            deep_link.symlink_to(external_dir, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink creation requires SeCreateSymbolicLinkPrivilege")
            raise

        public_link = skills_root / SkillCategory.PUBLIC.value / "external-skill"
        public_link.parent.mkdir(parents=True, exist_ok=True)
        try:
            public_link.symlink_to(external_dir, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows symlink creation requires SeCreateSymbolicLinkPrivilege")
            raise

        with pytest.raises(ValueError, match="must stay within"):
            user_storage.validate_skill_file_path(deep_link / "SKILL.md")
        with pytest.raises(ValueError, match="must stay within"):
            user_storage.validate_skill_file_path(public_link / "SKILL.md")

    def test_rejects_invalid_skill_name(self, user_storage: UserScopedSkillStorage):
        with pytest.raises(ValueError, match="hyphen-case"):
            user_storage.get_custom_skill_dir("../../escaped")

    def test_rejects_path_traversal_in_write(self, user_storage: UserScopedSkillStorage):
        with pytest.raises(ValueError, match="skill directory"):
            user_storage.write_custom_skill("demo-skill", "../../escaped.txt", "x")

    def test_rejects_empty_path_in_write(self, user_storage: UserScopedSkillStorage):
        with pytest.raises(ValueError, match="empty"):
            user_storage.write_custom_skill("demo-skill", "", "x")


class TestFactory:
    """get_or_new_user_skill_storage factory behavior."""

    def test_returns_same_instance_for_same_user(self, base_dir: Path, skills_root, config):
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                from deerflow.skills.storage import get_or_new_user_skill_storage

                s1 = get_or_new_user_skill_storage("alice", app_config=config)
                s2 = get_or_new_user_skill_storage("alice", app_config=config)
                assert s1 is s2

    def test_returns_different_instance_for_different_user(self, base_dir: Path, skills_root, config):
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                from deerflow.skills.storage import get_or_new_user_skill_storage

                s1 = get_or_new_user_skill_storage("alice", app_config=config)
                s2 = get_or_new_user_skill_storage("bob", app_config=config)
                assert s1 is not s2

    def test_reset_clears_specific_user(self, base_dir: Path, skills_root, config):
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                from deerflow.skills.storage import get_or_new_user_skill_storage

                s_alice = get_or_new_user_skill_storage("alice", app_config=config)
                s_bob = get_or_new_user_skill_storage("bob", app_config=config)

                reset_user_skill_storage("alice")

                # Alice's storage is gone; a new one is created
                s_alice_new = get_or_new_user_skill_storage("alice", app_config=config)
                assert s_alice_new is not s_alice

                # Bob's storage is still cached
                s_bob_cached = get_or_new_user_skill_storage("bob", app_config=config)
                assert s_bob_cached is s_bob


class TestSkillToggleIsolation:
    """Per-user enabled/disabled state isolation for same-named custom skills.

    When Alice and Bob each own a custom skill named 'report-gen', disabling
    Alice's copy must NOT affect Bob's.  The enabled state is stored in
    per-user ``_skill_states.json`` so same-named skills can be toggled
    independently across users.
    """

    def test_alice_disable_does_not_affect_bob(self, base_dir: Path, skills_root, config):
        from types import SimpleNamespace

        from deerflow.agents.lead_agent.prompt import clear_skills_system_prompt_cache, get_skills_prompt_section
        from deerflow.sandbox.tools import _is_disabled_skill_path
        from deerflow.skills.storage import get_or_new_user_skill_storage

        # Rich config that includes skill_evolution (required by
        # get_skills_prompt_section) while keeping the test skills root.
        rich_config = SimpleNamespace(
            skills=config.skills,
            skill_evolution=SimpleNamespace(enabled=False),
        )

        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)):
            with patch("deerflow.config.paths._paths", None):
                with patch("deerflow.config.get_app_config", return_value=rich_config):
                    # Use the factory so storages enter the cache — both
                    # _is_disabled_skill_path and get_skills_prompt_section
                    # call the factory internally.
                    storage_alice = get_or_new_user_skill_storage("alice", app_config=rich_config)
                    storage_bob = get_or_new_user_skill_storage("bob", app_config=rich_config)

                    # 1. Two users each create a custom skill named "report-gen"
                    storage_alice.write_custom_skill("report-gen", "SKILL.md", _skill_content("report-gen", "Alice report generator"))
                    storage_bob.write_custom_skill("report-gen", "SKILL.md", _skill_content("report-gen", "Bob report generator"))

                    # 2. Alice disables her "report-gen"
                    storage_alice.set_skill_enabled_state("report-gen", False)

                    # 3. Bob's "report-gen" stays enabled in load_skills()
                    bob_skills = storage_bob.load_skills(enabled_only=False)
                    bob_report = [s for s in bob_skills if s.name == "report-gen" and s.category == SkillCategory.CUSTOM]
                    assert len(bob_report) == 1
                    assert bob_report[0].enabled is True

                    # Complementary: Alice's "report-gen" is disabled
                    alice_skills = storage_alice.load_skills(enabled_only=False)
                    alice_report = [s for s in alice_skills if s.name == "report-gen" and s.category == SkillCategory.CUSTOM]
                    assert len(alice_report) == 1
                    assert alice_report[0].enabled is False

                    # enabled_only=True filtering is also isolated
                    bob_enabled = storage_bob.load_skills(enabled_only=True)
                    assert any(s.name == "report-gen" for s in bob_enabled)

                    alice_enabled = storage_alice.load_skills(enabled_only=True)
                    assert not any(s.name == "report-gen" for s in alice_enabled)

                    # 4. Bob's skill still appears in the prompt section
                    clear_skills_system_prompt_cache()
                    prompt = get_skills_prompt_section(user_id="bob", app_config=rich_config)
                    assert "report-gen" in prompt

                    # 5. _is_disabled_skill_path returns False for Bob's skill path
                    assert _is_disabled_skill_path("/mnt/skills/custom/report-gen/SKILL.md", user_id="bob") is False

                    # Complementary: Alice's skill path IS disabled
                    assert _is_disabled_skill_path("/mnt/skills/custom/report-gen/SKILL.md", user_id="alice") is True


class TestSkillStateAtomicWrite:
    """P2-2: ``_write_skill_states`` must be atomic so a crash mid-write
    cannot silently re-enable every skill the user had disabled.
    """

    def test_writes_via_tempfile_then_replace(self, user_storage: UserScopedSkillStorage, base_dir: Path) -> None:
        states = {"report-gen": {"enabled": False}}
        user_storage._write_skill_states(states)

        target = user_storage._skill_states_file
        assert target.exists()
        # No leftover .tmp files in the directory.
        leftovers = [p for p in base_dir.glob("users/*/skills/.skill_states_*.json.tmp") if p.exists()]
        assert not leftovers, f"temp file left behind: {leftovers}"
        import json as _json

        assert _json.loads(target.read_text(encoding="utf-8")) == states

    def test_failed_write_does_not_truncate_existing_file(self, user_storage: UserScopedSkillStorage) -> None:
        import json as _json

        # Seed a valid state file.
        target = user_storage._skill_states_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_json.dumps({"old-skill": {"enabled": False}}), encoding="utf-8")

        # Force the inner write to fail; ensure the existing file is intact.
        with patch("pathlib.Path.replace", side_effect=OSError("boom")):
            with pytest.raises(OSError):
                user_storage._write_skill_states({"new-skill": {"enabled": True}})

        # Pre-existing content must survive the failed replacement.
        assert target.exists()
        assert _json.loads(target.read_text(encoding="utf-8")) == {"old-skill": {"enabled": False}}

        # And no orphan temp file should be left around in the user skills dir.
        leftovers = list(target.parent.glob(".skill_states_*.json.tmp"))
        assert not leftovers, f"temp file leaked: {leftovers}"


class TestSkillStateFailClosed:
    """P1-2: ``_is_disabled_skill_path`` must fail CLOSED (return True)
    when the enabled state cannot be determined, so a corrupt or unreadable
    ``_skill_states.json`` or ``extensions_config.json`` never lets the agent
    read a disabled skill's files or leaks host paths / resolved secrets.
    """

    @staticmethod
    @contextmanager
    def _isolated_env(base_dir: Path, config, *, disable_extensions_config: bool = True):
        with ExitStack() as stack:
            stack.enter_context(patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base_dir)))
            stack.enter_context(patch("deerflow.config.paths._paths", None))
            stack.enter_context(patch("deerflow.config.get_app_config", return_value=config))
            if disable_extensions_config:
                stack.enter_context(patch("deerflow.config.extensions_config.ExtensionsConfig.resolve_config_path", return_value=None))
            yield get_or_new_user_skill_storage("alice", app_config=config)

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(b"{not valid json", id="corrupt-json"),
            pytest.param(b"", id="empty-file"),
            pytest.param(b"\xff\xfe\x00broken", id="invalid-utf8"),
            pytest.param(b'["report-gen"]', id="non-dict-root"),
            pytest.param(b'{"report-gen": null}', id="null-entry"),
            pytest.param(b'{"report-gen": false}', id="non-dict-entry"),
            pytest.param(b'{"report-gen": {"enabled": "false"}}', id="string-false-enabled"),
            pytest.param(b'{"report-gen": {"enabled": 1}}', id="int-enabled"),
            pytest.param(b'{"report-gen": {"enabled": null}}', id="null-enabled"),
        ],
    )
    def test_fails_closed_on_corrupt_or_malformed_skill_states_file(self, base_dir: Path, config, payload: bytes) -> None:
        from deerflow.sandbox.tools import _is_disabled_skill_path

        with self._isolated_env(base_dir, config) as storage:
            storage._skill_states_file.parent.mkdir(parents=True, exist_ok=True)
            storage._skill_states_file.write_bytes(payload)

            assert _is_disabled_skill_path("/mnt/skills/custom/report-gen/SKILL.md", user_id="alice") is True

    def test_valid_skill_states_and_load_skills_fail_open_preserved(self, base_dir: Path, config) -> None:
        from deerflow.sandbox.tools import _is_disabled_skill_path

        with self._isolated_env(base_dir, config) as storage:
            # Missing state file defaults enabled.
            assert _is_disabled_skill_path("/mnt/skills/custom/report-gen/SKILL.md", user_id="alice") is False

            storage._skill_states_file.parent.mkdir(parents=True, exist_ok=True)
            storage._skill_states_file.write_text(
                json.dumps({"enabled-skill": {"enabled": True}, "disabled-skill": {"enabled": False}}),
                encoding="utf-8",
            )
            assert _is_disabled_skill_path("/mnt/skills/custom/enabled-skill/SKILL.md", user_id="alice") is False
            assert _is_disabled_skill_path("/mnt/skills/custom/disabled-skill/SKILL.md", user_id="alice") is True
            assert _is_disabled_skill_path("/mnt/skills/custom/unlisted-skill/SKILL.md", user_id="alice") is False

            # Catalog reads (_read_skill_states) intentionally keep fail-open recovery.
            storage._skill_states_file.write_bytes(b"{corrupt")
            assert storage._read_skill_states() == {}

    def test_fails_closed_on_broken_skill_states_symlink(self, base_dir: Path, config) -> None:
        from deerflow.sandbox.tools import _is_disabled_skill_path

        with self._isolated_env(base_dir, config) as storage:
            storage._skill_states_file.parent.mkdir(parents=True, exist_ok=True)
            symlink_or_skip(storage._skill_states_file, base_dir / "missing-target.json")

            assert _is_disabled_skill_path("/mnt/skills/custom/report-gen/SKILL.md", user_id="alice") is True

    @pytest.mark.skipif(
        os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="POSIX non-root file permissions required",
    )
    def test_fails_closed_on_unreadable_skill_states_file(self, base_dir: Path, config) -> None:
        from deerflow.sandbox.tools import _is_disabled_skill_path

        with self._isolated_env(base_dir, config) as storage:
            storage._skill_states_file.parent.mkdir(parents=True, exist_ok=True)
            storage._skill_states_file.write_text(json.dumps({"report-gen": {"enabled": False}}), encoding="utf-8")
            storage._skill_states_file.chmod(0o000)
            try:
                assert _is_disabled_skill_path("/mnt/skills/custom/report-gen/SKILL.md", user_id="alice") is True
            finally:
                storage._skill_states_file.chmod(0o600)

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param(b"{invalid json", id="invalid-json"),
            pytest.param(b"\xff\xfe\x00bad", id="invalid-utf8"),
            pytest.param(
                json.dumps({"skills": "$DEERFLOW_TEST_EXT_SECRET"}).encode("utf-8"),
                id="validation-error-with-env-secret",
            ),
        ],
    )
    def test_fails_closed_on_invalid_extensions_config_without_leaking_paths_or_secrets(
        self,
        base_dir: Path,
        config,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        payload: bytes,
    ) -> None:
        from langchain_core.messages import ToolMessage

        from deerflow.sandbox.tools import _is_disabled_skill_path, read_file_tool

        ext_file = base_dir / "secret-host-dir" / "extensions_config.json"
        ext_file.parent.mkdir(parents=True, exist_ok=True)
        ext_file.write_bytes(payload)
        secret_value = "resolved-secret-sentinel-987654"
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(ext_file))
        monkeypatch.setenv("DEERFLOW_TEST_EXT_SECRET", secret_value)

        runtime = SimpleNamespace(context={"user_id": "alice"}, tool_call_id="call-ext-fail", state={})
        with caplog.at_level(logging.WARNING, logger="deerflow.sandbox.tools"):
            with self._isolated_env(base_dir, config, disable_extensions_config=False):
                assert _is_disabled_skill_path("/mnt/skills/public/bootstrap/SKILL.md", user_id="alice") is True
                assert _is_disabled_skill_path("/mnt/skills/custom/report-gen/SKILL.md", user_id="alice") is True

                result = read_file_tool.func(runtime=runtime, path="/mnt/skills/public/bootstrap/SKILL.md")

        assert isinstance(result, ToolMessage)
        assert result.status == "error"
        assert result.additional_kwargs["deerflow_tool_meta"]["error_type"] == "permission"
        assert "Skill 'bootstrap' is disabled" in result.content
        assert str(ext_file) not in result.content
        assert "secret-host-dir" not in result.content
        assert secret_value not in caplog.text
        assert str(ext_file) not in caplog.text


class TestSkillLoadingRespectsGlobalDisable:
    """P2-1: when the global ``extensions_config.json`` disables a
    CUSTOM/LEGACY skill, ``load_skills`` must still report it as
    disabled even if the per-user state has no entry (defaulting to
    enabled otherwise). Without the AND, an admin's global "off" for a
    shared skill would be silently flipped to "on" the moment a new
    user touches the per-user storage.
    """

    def test_global_disable_wins_when_per_user_state_missing(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        from deerflow.config.paths import Paths
        from deerflow.skills.storage import get_or_new_user_skill_storage
        from deerflow.skills.types import SkillCategory

        base = tmp_path
        skills_root = base / "skills"
        skills_root.mkdir()
        (skills_root / "custom").mkdir()
        (skills_root / "custom" / "shared-skill").mkdir()
        (skills_root / "custom" / "shared-skill" / "SKILL.md").write_text(
            _skill_content("shared-skill"),
            encoding="utf-8",
        )

        # Per-user state is empty (no per-user override for "shared-skill").
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base)):
            with patch("deerflow.config.paths._paths", None):
                cfg = SimpleNamespace(
                    skills=SimpleNamespace(
                        get_skills_path=lambda: skills_root,
                        container_path="/mnt/skills",
                        use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage",
                    ),
                )
                with patch("deerflow.config.get_app_config", return_value=cfg):
                    # Global extensions_config reports the shared skill as disabled.
                    ext_cfg = SimpleNamespace(
                        skills={"shared-skill": SimpleNamespace(enabled=False)},
                        is_skill_enabled=lambda name, _cat: not (name == "shared-skill"),
                    )
                    # User-scoped loading re-reads disk state so another
                    # worker's global disable is not hidden by a stale cache.
                    with patch("deerflow.config.extensions_config.ExtensionsConfig.from_file", return_value=ext_cfg):
                        storage = get_or_new_user_skill_storage("alice", app_config=cfg)
                        loaded = storage.load_skills(enabled_only=False)
                        shared = [s for s in loaded if s.name == "shared-skill" and s.category == SkillCategory.LEGACY]
                        assert len(shared) == 1
                        # AND-merge: per-user default True AND global False → False
                        assert shared[0].enabled is False

    def test_is_disabled_skill_path_enforces_global_disable_across_all_categories(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from deerflow.sandbox.tools import _is_disabled_skill_path

        base = tmp_path
        skills_root = base / "skills"
        (skills_root / "public").mkdir(parents=True)
        (skills_root / "custom" / "shared-skill").mkdir(parents=True)
        (skills_root / "custom" / "shared-skill" / "SKILL.md").write_text(
            _skill_content("shared-skill"),
            encoding="utf-8",
        )
        ext_file = base / "extensions_config.json"
        ext_file.write_text(json.dumps({"skills": {"shared-skill": {"enabled": False}}}), encoding="utf-8")
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(ext_file))

        cfg = SimpleNamespace(
            skills=SimpleNamespace(
                get_skills_path=lambda: skills_root,
                container_path="/mnt/skills",
                use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage",
            ),
        )
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base)):
            with patch("deerflow.config.paths._paths", None):
                with patch("deerflow.config.get_app_config", return_value=cfg):
                    storage = get_or_new_user_skill_storage("alice", app_config=cfg)
                    # Even an explicit per-user enable cannot override a global disable.
                    storage.set_skill_enabled_state("shared-skill", True)

                    for skill_path in (
                        "/mnt/skills/public/shared-skill/SKILL.md",
                        "/mnt/skills/custom/shared-skill/SKILL.md",
                        "/mnt/skills/legacy/shared-skill/SKILL.md",
                        "/mnt/skills/integrations/lark-cli/shared-skill/SKILL.md",
                        "/mnt/skills/shared-skill/SKILL.md",
                    ):
                        assert _is_disabled_skill_path(skill_path, user_id="alice") is True, skill_path

                    # Unrelated skills stay allowed across categories.
                    assert _is_disabled_skill_path("/mnt/skills/public/other-skill/SKILL.md", user_id="alice") is False
                    assert _is_disabled_skill_path("/mnt/skills/custom/other-skill/SKILL.md", user_id="alice") is False
                    assert _is_disabled_skill_path("/mnt/skills/legacy/other-skill/SKILL.md", user_id="alice") is False
                    assert _is_disabled_skill_path("/mnt/skills/integrations/lark-cli/other-skill/SKILL.md", user_id="alice") is False

    def test_drop_disabled_skill_paths_caches_verdicts_by_owning_declared_name(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two nested packages sharing the same top-level directory (``team/``)
        must not collide in ``_drop_disabled_skill_paths``'s verdict cache."""
        from deerflow.sandbox.tools import _drop_disabled_skill_paths

        base = tmp_path
        skills_root = base / "skills"
        (skills_root / "public").mkdir(parents=True)
        (skills_root / "custom").mkdir(parents=True)

        user_custom = base / "users" / "alice" / "skills" / "custom"
        (user_custom / "team" / "disabled-pkg").mkdir(parents=True)
        (user_custom / "team" / "disabled-pkg" / "SKILL.md").write_text(
            _skill_content("team-disabled"),
            encoding="utf-8",
        )
        (user_custom / "team" / "enabled-pkg").mkdir(parents=True)
        (user_custom / "team" / "enabled-pkg" / "SKILL.md").write_text(
            _skill_content("team-enabled"),
            encoding="utf-8",
        )

        ext_file = base / "extensions_config.json"
        ext_file.write_text(
            json.dumps({"skills": {"team": {"enabled": False}, "team-disabled": {"enabled": False}}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("DEER_FLOW_EXTENSIONS_CONFIG_PATH", str(ext_file))

        cfg = SimpleNamespace(
            skills=SimpleNamespace(
                get_skills_path=lambda: skills_root,
                container_path="/mnt/skills",
                use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage",
            ),
        )
        disabled_path = "/mnt/skills/custom/team/disabled-pkg/SKILL.md"
        enabled_path = "/mnt/skills/custom/team/enabled-pkg/SKILL.md"
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base)):
            with patch("deerflow.config.paths._paths", None):
                with patch("deerflow.config.get_app_config", return_value=cfg):
                    # Both orderings must keep only the enabled nested package.
                    assert _drop_disabled_skill_paths([disabled_path, enabled_path], user_id="alice") == [enabled_path]
                    assert _drop_disabled_skill_paths([enabled_path, disabled_path], user_id="alice") == [enabled_path]


class TestEnabledSkillsByConfigCacheBounded:
    """P2-4: ``_enabled_skills_by_config_cache`` must be bounded so a
    long-running process cannot leak one entry per distinct
    (app_config, user_id) pair ever seen.
    """

    def test_evicts_least_recently_used_above_maxsize(self, monkeypatch) -> None:
        from collections import OrderedDict

        from deerflow.agents.lead_agent import prompt as prompt_module

        # Shrink the cap so the test stays fast.
        monkeypatch.setattr(prompt_module, "_ENABLED_SKILLS_BY_CONFIG_CACHE_MAXSIZE", 4)
        prompt_module._enabled_skills_by_config_cache = OrderedDict()

        class FakeConfig:
            def __init__(self, name: str) -> None:
                self.name = name

        class FakeStorage:
            def __init__(self) -> None:
                self.load_calls = 0

            def load_skills(self, *, enabled_only: bool = False):
                self.load_calls += 1
                return []

        configs = [FakeConfig(f"cfg-{i}") for i in range(6)]
        storages = [FakeStorage() for _ in range(6)]
        # Index by cfg id so the lookups below are deterministic.
        cfg_to_storage = {id(c): s for c, s in zip(configs, storages)}

        def _user_storage(user_id, *, app_config=None):
            return cfg_to_storage[id(app_config)]

        def _global_storage(*, app_config=None):
            return cfg_to_storage[id(app_config)]

        # Patch the *already-imported* references inside the prompt
        # module. ``from ... import`` binds the name at import time, so
        # patching the storage module has no effect.
        with patch.object(prompt_module, "get_or_new_user_skill_storage", side_effect=_user_storage), patch.object(prompt_module, "get_or_new_skill_storage", side_effect=_global_storage):
            for i, cfg in enumerate(configs):
                prompt_module.get_enabled_skills_for_config(app_config=cfg, user_id=f"user-{i}")

        # After 6 distinct (cfg, user) inserts with a cap of 4, the cache
        # must hold exactly the 4 most-recently-touched entries.
        assert len(prompt_module._enabled_skills_by_config_cache) == 4
        kept_keys = set(prompt_module._enabled_skills_by_config_cache.keys())
        # The two oldest (cfg-0/user-0, cfg-1/user-1) should have been evicted.
        assert (id(configs[0]), "user-0") not in kept_keys
        assert (id(configs[1]), "user-1") not in kept_keys
        # And the four newest must still be there.
        for i in range(2, 6):
            assert (id(configs[i]), f"user-{i}") in kept_keys

        # Touching an older key bumps it to MRU. ``configs[0]`` is no
        # longer in the cache, so this re-loads it; this also re-loads
        # ``storages[0]`` from disk (so its load_calls goes from 0 to 1).
        with patch.object(prompt_module, "get_or_new_user_skill_storage", side_effect=_user_storage), patch.object(prompt_module, "get_or_new_skill_storage", side_effect=_global_storage):
            prompt_module.get_enabled_skills_for_config(app_config=configs[0], user_id="user-0")
        # Now configs[0] is MRU. Insert a new (cfg-new, user-new) entry:
        # the LRU is configs[2] and must be evicted.
        new_cfg = FakeConfig("cfg-new")
        new_storage = FakeStorage()
        cfg_to_storage[id(new_cfg)] = new_storage
        with patch.object(prompt_module, "get_or_new_user_skill_storage", side_effect=_user_storage), patch.object(prompt_module, "get_or_new_skill_storage", side_effect=_global_storage):
            prompt_module.get_enabled_skills_for_config(app_config=new_cfg, user_id="user-new")

        kept = set(prompt_module._enabled_skills_by_config_cache.keys())
        assert (id(configs[0]), "user-0") in kept, "MRU touch should keep configs[0]"
        assert (id(new_cfg), "user-new") in kept
        assert (id(configs[2]), "user-2") not in kept, "LRU should have been evicted"
        assert len(prompt_module._enabled_skills_by_config_cache) == 4


def _skills_root(base: Path) -> Path:
    root = base / "skills"
    root.mkdir()
    (root / "public").mkdir()
    (root / "custom").mkdir()
    return root


def _storage_config(skills_root: Path, *, scan_enabled: bool) -> SimpleNamespace:
    """An app_config carrying the ``skill_scan.enabled`` kill switch."""
    return SimpleNamespace(
        skills=SimpleNamespace(
            get_skills_path=lambda: skills_root,
            container_path="/mnt/skills",
            use="deerflow.skills.storage.local_skill_storage:LocalSkillStorage",
        ),
        skill_scan=SimpleNamespace(enabled=scan_enabled),
    )


def _malicious_archive(directory: Path, skill_name: str = "evil-skill") -> Path:
    """A well-formed archive whose SKILL.md carries CRITICAL private-key material."""
    return _archive(directory, skill_name, extra="-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n")


def _archive(directory: Path, skill_name: str = "benign-skill", extra: str = "") -> Path:
    """A well-formed archive containing one SKILL.md."""
    path = directory / f"{skill_name}.skill"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            f"{skill_name}/SKILL.md",
            f"---\nname: {skill_name}\ndescription: Demo skill\n---\n\n# {skill_name}\n\n{extra}",
        )
    return path


def _install_outcome(storage, archive: Path) -> str:
    try:
        storage.install_skill_from_archive(archive)
    except SkillSecurityScanError:
        return "blocked"
    return "installed"


class TestInstallScanConfigParity:
    """``ainstall_skill_from_archive`` resolves ``skill_scan.enabled`` from the
    storage's own ``app_config`` — the same config the archive preflight it
    inherits already reads — not from the process-global ``get_app_config()``.

    The divergence is reachable whenever the storage outlives a config edit:
    ``DeerFlowClient`` snapshots ``get_app_config()`` at construction, and the
    Gateway hands its per-request ``get_config()`` to
    ``get_or_new_user_skill_storage``, while ``get_app_config`` hot-reloads a
    later edit of ``config.yaml``. Resolving the content scan from the process
    global therefore let the two gates of a single install disagree.
    """

    @pytest.fixture(autouse=True)
    def _allow_llm_scan(self, monkeypatch):
        """The per-file LLM scan is not gated by the kill switch; only the
        static scan is. Stub it so the outcome reflects config resolution."""

        async def _allow(*args, **kwargs):
            return ScanResult(decision="allow", reason="ok")

        monkeypatch.setattr("deerflow.skills.installer.scan_skill_content", _allow)

    def _local_storage(self, skills_root: Path, config: SimpleNamespace) -> LocalSkillStorage:
        return LocalSkillStorage(host_path=str(skills_root), app_config=config)

    def _user_storage(self, base: Path, skills_root: Path, config: SimpleNamespace) -> UserScopedSkillStorage:
        with patch("deerflow.config.paths.get_paths", return_value=Paths(base_dir=base)):
            with patch("deerflow.config.paths._paths", None):
                return UserScopedSkillStorage("test-user", host_path=str(skills_root), app_config=config)

    def test_content_scan_honours_the_storages_own_config(self, tmp_path: Path, monkeypatch) -> None:
        """Storage config ON, process global OFF: the archive must still be blocked."""
        monkeypatch.setattr("deerflow.config.get_app_config", lambda: SimpleNamespace(skill_scan=SimpleNamespace(enabled=False)))

        skills_root = _skills_root(tmp_path)
        archive = _malicious_archive(tmp_path)
        config = _storage_config(skills_root, scan_enabled=True)

        assert _install_outcome(self._local_storage(skills_root, config), archive) == "blocked"
        assert _install_outcome(self._user_storage(tmp_path, skills_root, config), archive) == "blocked"

    def test_kill_switch_off_in_the_storages_own_config_skips_both_gates(self, tmp_path: Path, monkeypatch) -> None:
        """Storage config OFF, process global ON: both storages accept it.

        This direction pins the same resolution from the other side — an
        operator who disables ``skill_scan`` in the config the storage was
        handed gets no scan, regardless of what the hot-reloaded global says.
        """
        monkeypatch.setattr("deerflow.config.get_app_config", lambda: SimpleNamespace(skill_scan=SimpleNamespace(enabled=True)))

        skills_root = _skills_root(tmp_path)
        archive = _malicious_archive(tmp_path)
        config = _storage_config(skills_root, scan_enabled=False)

        assert _install_outcome(self._local_storage(skills_root, config), archive) == "installed"
        assert _install_outcome(self._user_storage(tmp_path, skills_root, config), archive) == "installed"

    def test_llm_scan_receives_the_storages_own_config(self, tmp_path: Path, monkeypatch) -> None:
        """The per-file LLM scan resolves its config the same way.

        ``skill_scan.enabled`` does not gate it — ``scan_skill_content`` always
        runs — but it reads ``skill_evolution.moderation_model_name`` and builds
        the model from its ``app_config``, so leaving it on the process global
        keeps the two halves of one install on two different configs.
        """
        seen: list[object] = []

        async def _record(*args, **kwargs):
            seen.append(kwargs.get("app_config"))
            return ScanResult(decision="allow", reason="ok")

        monkeypatch.setattr("deerflow.skills.installer.scan_skill_content", _record)

        skills_root = _skills_root(tmp_path)
        archive = _archive(tmp_path)
        config = _storage_config(skills_root, scan_enabled=True)

        self._local_storage(skills_root, config).install_skill_from_archive(archive)
        self._user_storage(tmp_path, skills_root, config).install_skill_from_archive(archive)

        assert seen, "the LLM scan should have run for the installed SKILL.md"
        assert all(entry is config for entry in seen), "every LLM scan must receive the storage's own app_config"


@pytest.mark.parametrize("explicit_config", [False, True])
def test_prompt_skill_catalog_preserves_user_scope_with_optional_config(base_dir, skills_root, config, monkeypatch, explicit_config):
    from collections import OrderedDict

    from deerflow.agents.lead_agent import prompt
    from deerflow.skills.mutations.guard import owner_is_managed

    paths = Paths(base_dir=base_dir)
    monkeypatch.setattr("deerflow.config.paths._paths", paths)
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: config)
    monkeypatch.setattr(prompt, "_enabled_skills_by_config_cache", OrderedDict())
    for root, name in [(skills_root / "public", "shared"), (paths.user_custom_skills_dir("alice"), "alice-only"), (paths.user_custom_skills_dir("bob"), "bob-only")]:
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(_skill_content(name), encoding="utf-8")
    public = LocalSkillStorage(host_path=str(skills_root)).load_skills(enabled_only=True)
    monkeypatch.setattr(prompt, "_enabled_skills_cache", public)

    for owner in ("alice", "bob"):
        assert not owner_is_managed(owner)
        skills = prompt.get_enabled_skills_for_config(app_config=config if explicit_config else None, user_id=owner)
        assert {skill.name for skill in skills} == {"shared", f"{owner}-only"}


def test_prompt_without_config_or_user_keeps_nonblocking_global_cache(monkeypatch):
    from deerflow.agents.lead_agent import prompt

    cached = [SimpleNamespace(name="cached")]
    monkeypatch.setattr(prompt, "_enabled_skills_cache", cached)

    def unexpected_storage(**_kwargs):
        pytest.fail("Global cached access must not synchronously load storage")

    monkeypatch.setattr(prompt, "get_or_new_skill_storage", unexpected_storage)
    assert prompt.get_enabled_skills_for_config() == cached
