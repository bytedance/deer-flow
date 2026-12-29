"""Tests for user-scoped path resolution in Paths."""

import os
import stat
from pathlib import Path

import pytest

from deerflow.config.paths import Paths


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    return Paths(tmp_path)


class TestValidateUserId:
    def test_rejects_path_traversal(self, paths: Paths):
        with pytest.raises(ValueError, match="Invalid user_id"):
            paths.user_dir("../escape")

    def test_rejects_empty(self, paths: Paths):
        with pytest.raises(ValueError, match="Invalid user_id"):
            paths.user_dir("")

    def test_rejects_trailing_newline(self, paths: Paths):
        with pytest.raises(ValueError, match="Invalid user_id"):
            paths.user_dir("alice\n")


class TestMakeSafeUserId:
    def test_unsafe_chars_are_sanitized_with_stable_suffix(self):
        from deerflow.config.paths import make_safe_user_id

        result = make_safe_user_id("user@example.com")
        # Sanitized prefix plus a stable digest of the original.
        assert result.startswith("user-example-com-")
        assert len(result.rsplit("-", 1)[1]) == 16
        assert result == "user-example-com-b4c9a289323b21a0"
        assert make_safe_user_id("user@example.com") == result

    def test_sanitized_id_passes_validation(self, paths: Paths):
        from deerflow.config.paths import make_safe_user_id

        safe = make_safe_user_id("用户/../etc")
        # Must be usable as a filesystem-scoped bucket without raising.
        assert paths.user_dir(safe) == paths.base_dir / "users" / safe

    def test_distinct_unsafe_ids_do_not_collide(self):
        from deerflow.config.paths import make_safe_user_id

        assert make_safe_user_id("a.b") != make_safe_user_id("a/b")

    def test_empty_id_rejected(self):
        from deerflow.config.paths import make_safe_user_id

        with pytest.raises(ValueError, match="non-empty"):
            make_safe_user_id("")


class TestValidateIntegrationId:
    @pytest.mark.parametrize("integration_id", [".", ".."])
    def test_rejects_dot_and_dotdot(self, integration_id):
        from deerflow.config.paths import _validate_integration_id

        with pytest.raises(ValueError, match="Invalid integration_id"):
            _validate_integration_id(integration_id)

    def test_rejects_trailing_newline(self):
        from deerflow.config.paths import _validate_integration_id

        with pytest.raises(ValueError, match="Invalid integration_id"):
            _validate_integration_id("lark-cli\n")


class TestValidateProjectId:
    def test_rejects_trailing_newline(self, paths: Paths):
        with pytest.raises(ValueError, match="Invalid project_id"):
            paths.user_project_dir("alice", "project\n")


class TestUserDir:
    def test_prepare_user_dir_migrates_unique_legacy_unsafe_bucket(self, paths: Paths):
        from deerflow.config.paths import make_safe_user_id

        raw = "user@example.com"
        safe = make_safe_user_id(raw)
        legacy_dir = paths.base_dir / "users" / "user-example-com-63a710569261a24b"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "memory.json").write_text('{"legacy": true}\n', encoding="utf-8")

        assert paths.prepare_user_dir_for_raw_id(raw) == safe

        current_dir = paths.user_dir(safe)
        assert current_dir.exists()
        assert not legacy_dir.exists()
        assert (current_dir / "memory.json").read_text(encoding="utf-8") == '{"legacy": true}\n'

    def test_prepare_user_dir_never_migrates_another_users_bucket(self, paths: Paths):
        """A different raw ID with the same sanitized prefix has a different legacy digest."""
        import hashlib

        from deerflow.config.paths import make_safe_user_id

        users_dir = paths.base_dir / "users"
        other_legacy = users_dir / f"a-b-{hashlib.sha1(b'a/b').hexdigest()[:16]}"
        other_legacy.mkdir(parents=True)
        arbitrary_16_hex = users_dir / "a-b-1111111111111111"
        arbitrary_16_hex.mkdir(parents=True)

        assert paths.prepare_user_dir_for_raw_id("a.b") == make_safe_user_id("a.b")

        assert not paths.user_dir(make_safe_user_id("a.b")).exists()
        assert other_legacy.exists()
        assert arbitrary_16_hex.exists()


class TestUserAgentMemoryFile:
    def test_user_agent_memory_file(self, paths: Paths):
        expected = paths.base_dir / "users" / "bob" / "agents" / "myagent" / "memory.json"
        assert paths.user_agent_memory_file("bob", "myagent") == expected


class TestUserThreadDir:
    def test_thread_dir_no_user_id_falls_back_to_legacy(self, paths: Paths):
        expected = paths.base_dir / "threads" / "t1"
        assert paths.thread_dir("t1") == expected


class TestHostPathsWithUserId:
    def test_host_thread_dir_with_user_id(self, paths: Paths):
        result = paths.host_thread_dir("t1", user_id="u1")
        assert "users" in result
        assert "u1" in result
        assert "threads" in result
        assert "t1" in result


class TestEnsureAndDeleteWithUserId:
    def test_ensure_thread_dirs_creates_user_scoped(self, paths: Paths):
        paths.ensure_thread_dirs("t1", user_id="u1")
        assert paths.sandbox_work_dir("t1", user_id="u1").is_dir()
        assert paths.sandbox_uploads_dir("t1", user_id="u1").is_dir()
        assert paths.sandbox_outputs_dir("t1", user_id="u1").is_dir()
        assert paths.acp_workspace_dir("t1", user_id="u1").is_dir()

    def test_delete_thread_dir_removes_user_scoped(self, paths: Paths):
        paths.ensure_thread_dirs("t1", user_id="u1")
        assert paths.thread_dir("t1", user_id="u1").exists()
        paths.delete_thread_dir("t1", user_id="u1")
        assert not paths.thread_dir("t1", user_id="u1").exists()

    def test_delete_thread_dir_retries_read_only_files(self, paths: Paths, monkeypatch):
        """Windows refuses a read-only file even though the parent is writable."""
        paths.ensure_thread_dirs("t1", user_id="u1")
        artifact = paths.sandbox_outputs_dir("t1", user_id="u1") / "report.pdf"
        artifact.write_text("quarterly")
        artifact.chmod(0o444)
        real_unlink = os.unlink

        def windows_unlink(path, *args, **kwargs):
            # POSIX deletes through ``os.unlink(name, dir_fd=...)``, so the refusal
            # has to key on that call shape to fire anywhere but Windows.
            dir_fd = kwargs.get("dir_fd")
            try:
                if dir_fd is not None:
                    mode = os.stat(path, dir_fd=dir_fd, follow_symlinks=False).st_mode
                else:
                    mode = os.stat(path).st_mode
            except FileNotFoundError:
                return real_unlink(path, *args, **kwargs)
            if stat.S_ISREG(mode) and not mode & stat.S_IWRITE:
                raise PermissionError(13, "Access is denied", str(path))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", windows_unlink)
        paths.delete_thread_dir("t1", user_id="u1")
        assert not paths.thread_dir("t1", user_id="u1").exists()

    def test_delete_thread_dir_keeps_raising_when_the_file_stays_locked(self, paths: Paths, monkeypatch):
        """A file still held open is a real failure; the retry must not swallow it."""
        paths.ensure_thread_dirs("t1", user_id="u1")
        (paths.sandbox_uploads_dir("t1", user_id="u1") / "notes.txt").write_text("x")

        def locked_unlink(path, *args, **kwargs):
            raise PermissionError(13, "The process cannot access the file", str(path))

        monkeypatch.setattr(os, "unlink", locked_unlink)
        with pytest.raises(PermissionError):
            paths.delete_thread_dir("t1", user_id="u1")
        assert paths.thread_dir("t1", user_id="u1").exists()

    def test_user_scoped_and_legacy_are_independent(self, paths: Paths):
        paths.ensure_thread_dirs("t1", user_id="u1")
        paths.ensure_thread_dirs("t1")
        # Both exist independently
        assert paths.thread_dir("t1", user_id="u1").exists()
        assert paths.thread_dir("t1").exists()
        # Delete one doesn't affect the other
        paths.delete_thread_dir("t1", user_id="u1")
        assert not paths.thread_dir("t1", user_id="u1").exists()
        assert paths.thread_dir("t1").exists()


class TestResolveVirtualPathWithUserId:
    def test_resolve_virtual_path_with_user_id(self, paths: Paths):
        paths.ensure_thread_dirs("t1", user_id="u1")
        result = paths.resolve_virtual_path("t1", "/mnt/user-data/workspace/file.txt", user_id="u1")
        expected_base = paths.sandbox_user_data_dir("t1", user_id="u1").resolve()
        assert str(result).startswith(str(expected_base))
