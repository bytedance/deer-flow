"""Local-filesystem implementation of ``SkillStorage``."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import shutil
import tempfile
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from deerflow.config.runtime_paths import resolve_path
from deerflow.constants import DEFAULT_SKILLS_CONTAINER_PATH
from deerflow.skills.history_lock import locked_history_file
from deerflow.skills.permissions import make_skill_written_path_sandbox_readable
from deerflow.skills.storage.skill_storage import SKILL_MD_FILE, SkillStorage, walk_skill_directories
from deerflow.skills.types import SkillCategory
from deerflow.utils.atomic_write import cleanup_failed_atomic_write
from deerflow.utils.host_paths import extended_length_path

logger = logging.getLogger(__name__)


def _publication_path_limit(root: Path) -> int:
    """Host path limit for the staged publication directory (indirection for tests)."""
    from deerflow.skills.installer import _host_path_limit

    return _host_path_limit(root)


# Bound for the best-effort temp-dir cleanup so a stalled filesystem (e.g. NFS)
# cannot hold back the install outcome propagating out of the finally block.
_INSTALL_TMP_CLEANUP_TIMEOUT_SECONDS = 5.0


class LocalSkillStorage(SkillStorage):
    """Skill storage backed by the local filesystem.

    Layout::

        <root>/public/<name>/SKILL.md
        <root>/custom/<name>/SKILL.md
        <root>/custom/.history/<name>.jsonl
    """

    def __init__(
        self,
        host_path: str | None = None,
        container_path: str = DEFAULT_SKILLS_CONTAINER_PATH,
        app_config=None,
    ) -> None:
        super().__init__(container_path=container_path)
        if host_path is None:
            from deerflow.config import get_app_config

            config = app_config or get_app_config()
            self._app_config = config
            self._host_root: Path = config.skills.get_skills_path()
        else:
            # Keep app_config as-is (may be None). This host_path constructor is used by
            # tests and non-user-scoped storage; eagerly calling get_app_config() here would
            # break config-free environments (e.g. CI). The skill_scan.enabled kill switch is
            # resolved lazily at scan time by skill_scan_enabled(), which also picks up
            # hot-reloaded config, so a None here is honored, not ignored.
            self._app_config = app_config
            self._host_root = resolve_path(host_path)

    # ------------------------------------------------------------------
    # Abstract operation implementations
    # ------------------------------------------------------------------

    def get_skills_root_path(self) -> Path:
        return self._host_root

    def custom_skill_exists(self, name: str) -> bool:
        return self.get_custom_skill_file(name).exists()

    def public_skill_exists(self, name: str) -> bool:
        normalized_name = self.validate_skill_name(name)
        return (self._host_root / SkillCategory.PUBLIC.value / normalized_name / SKILL_MD_FILE).exists()

    def _iter_skill_files(self) -> Iterable[tuple[SkillCategory, Path, Path]]:
        if not extended_length_path(self._host_root).exists():
            return
        for category in SkillCategory:
            category_path = self._host_root / category.value
            io_category_path = extended_length_path(category_path)
            if not io_category_path.exists() or not io_category_path.is_dir():
                continue
            for current_root, dir_names, file_names in walk_skill_directories(io_category_path):
                dir_names[:] = sorted(name for name in dir_names if not name.startswith("."))
                if SKILL_MD_FILE not in file_names:
                    continue
                # A directory containing SKILL.md is a package boundary. Any
                # nested SKILL.md files belong to that package's supporting
                # resources (for example eval fixtures), not to the runtime
                # skill registry. Namespace directories without SKILL.md still
                # recurse, preserving layouts such as public/team/helper.
                dir_names.clear()
                relative_dir = Path(current_root).relative_to(io_category_path)
                yield category, category_path, category_path / relative_dir / SKILL_MD_FILE

    def read_custom_skill(self, name: str) -> str:
        from deerflow.skills.mutations.guard import managed_read

        with managed_read(self):
            if not self.custom_skill_exists(name):
                raise FileNotFoundError(f"Custom skill '{name}' not found.")
            # Read BOM-tolerantly so a SKILL.md saved by a Windows editor does not
            # return its BOM as the first character of the content this API hands
            # back. The frontmatter path tolerates the BOM via ``_FRONTMATTER_RE``
            # instead, which only covers the front matter, not this whole-file read.
            return (self.get_custom_skill_dir(name) / SKILL_MD_FILE).read_text(encoding="utf-8-sig")

    def write_custom_skill(self, name: str, relative_path: str, content: str) -> None:
        with self._skill_projection_mutation(names=(name,)):
            target = self.validate_relative_path(relative_path, self.get_custom_skill_dir(name))
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = None
            try:
                # newline="" publishes the caller's bytes: a default text write
                # turns LF into os.linesep, so a SKILL.md written on Windows
                # reached disk with CRLF that the API never returned.
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", delete=False, dir=str(target.parent)) as tmp_file:
                    tmp_path = Path(tmp_file.name)
                    tmp_file.write(content)
                tmp_path.replace(target)
                make_skill_written_path_sandbox_readable(self.get_custom_skill_dir(name), target)
            finally:
                if tmp_path is not None:
                    cleanup_failed_atomic_write(tmp_path)

    def remove_custom_skill_file(self, name: str, relative_path: str) -> str | None:
        removal = ((SkillCategory.CUSTOM, Path(name)),)
        with self._skill_projection_mutation(remove=removal, names=(name,)):
            return super().remove_custom_skill_file(name, relative_path)

    async def ainstall_skill_from_archive(self, archive_path: str | Path) -> dict:
        from deerflow.skills.installer import _scan_skill_archive_contents_or_raise

        logger.info("Installing skill from %s", archive_path)
        path = Path(archive_path)
        # Fail fast on missing/non-file inputs so the caller sees the same error
        # shape regardless of where the bad path was discovered, instead of an
        # obscure zipfile.BadZipFile from _prepare_skill_archive.
        # ``Path.is_file`` calls ``os.stat`` under the hood — route through a
        # worker thread so the blocking-IO checker stays green.
        is_file = await asyncio.to_thread(path.is_file)
        if not is_file:
            raise FileNotFoundError(f"Skill archive not found or not a regular file: {path}")
        custom_dir = self._host_root / "custom"

        # The per-file security scan is an async LLM call and must stay on the
        # event loop; every filesystem phase around it runs in a worker thread.
        tmp = await asyncio.to_thread(tempfile.mkdtemp)
        try:
            skill_dir, skill_name, target = await asyncio.to_thread(self._prepare_skill_archive, path, Path(tmp), custom_dir, archive_path)

            await _scan_skill_archive_contents_or_raise(skill_dir, skill_name, app_config=self._app_config)

            await asyncio.to_thread(self._commit_skill_install, skill_dir, skill_name, custom_dir, target)
            logger.info("Skill %r installed to %s", skill_name, target)
        finally:
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(self._cleanup_install_tmp, tmp),
                    timeout=_INSTALL_TMP_CLEANUP_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                logger.warning("Timed out cleaning up skill install temp dir %s", tmp)

        return {
            "success": True,
            "skill_name": skill_name,
            "message": f"Skill '{skill_name}' installed successfully",
        }

    @staticmethod
    def _cleanup_install_tmp(tmp: str) -> None:
        """Best-effort removal that never masks the install outcome, but leaves a trace."""
        try:
            shutil.rmtree(tmp)
        except OSError:
            logger.warning("Failed to clean up skill install temp dir %s", tmp, exc_info=True)

    def _prepare_skill_archive(self, path: Path, tmp_path: Path, custom_dir: Path, archive_path: str | Path) -> tuple[Path, str, Path]:
        """Extract and validate the archive (blocking; runs off the event loop)."""
        import zipfile

        from deerflow.skills.installer import (
            SkillAlreadyExistsError,
            resolve_skill_dir_from_archive,
            safe_extract_skill_archive,
            scan_archive_preflight_or_raise,
        )
        from deerflow.skills.validation import _validate_skill_frontmatter

        if not path.is_file():
            if not path.exists():
                raise FileNotFoundError(f"Skill file not found: {archive_path}")
            raise ValueError(f"Path is not a file: {archive_path}")
        if path.suffix != ".skill":
            raise ValueError("File must have .skill extension")

        custom_dir.mkdir(parents=True, exist_ok=True)

        try:
            zf = zipfile.ZipFile(path, "r")
        except FileNotFoundError:
            raise FileNotFoundError(f"Skill file not found: {archive_path}") from None
        except (zipfile.BadZipFile, zipfile.LargeZipFile, IsADirectoryError, NotImplementedError):
            raise ValueError("File is not a valid ZIP archive") from None

        try:
            with zf:
                scan_archive_preflight_or_raise(path, app_config=self._app_config)
                safe_extract_skill_archive(zf, tmp_path)
        except zipfile.BadZipFile:
            # Member CRC/header errors can surface only when extraction reads the data.
            raise ValueError("File is not a valid ZIP archive") from None

        skill_dir = resolve_skill_dir_from_archive(tmp_path)

        is_valid, message, skill_name = _validate_skill_frontmatter(skill_dir)
        if not is_valid:
            raise ValueError(f"Invalid skill: {message}")
        if not skill_name or "/" in skill_name or "\\" in skill_name or ".." in skill_name:
            raise ValueError(f"Invalid skill name: {skill_name}")
        # The skill name becomes ``custom/<name>``; refuse names that cannot be
        # created as a host path component (Windows reserved device names) so
        # the install fails here instead of mid-write on the target host.
        self.validate_skill_name(skill_name, for_creation=True)

        target = custom_dir / skill_name
        if target.exists():
            raise SkillAlreadyExistsError(f"Skill '{skill_name}' already exists")

        return skill_dir, skill_name, target

    def _commit_skill_install(self, skill_dir: Path, skill_name: str, custom_dir: Path, target: Path) -> None:
        """Stage and move the validated skill into place (blocking; runs off the event loop)."""
        from deerflow.skills.installer import _host_path_length, _move_staged_skill_into_reserved_target

        with self._skill_projection_mutation(names=(skill_name,)):
            with tempfile.TemporaryDirectory(prefix=f".installing-{skill_name}-", dir=custom_dir) as staging_root:
                staging_target = Path(staging_root) / skill_name
                publication_limit = _publication_path_limit(custom_dir)
                if _host_path_length(staging_target) >= publication_limit:
                    raise ValueError(f"Skill '{skill_name}' cannot be published: the temporary publication path is too long for this filesystem")
                # The staging root's temp-dir name lengthens every member path, so
                # a nested member can outgrow the limit while the skill root fits.
                # Check members before copying: copytree wraps a child's
                # ENAMETOOLONG in shutil.Error, which carries no errno/winerror for
                # the translation below to recognize.
                for member in skill_dir.rglob("*"):
                    relative = member.relative_to(skill_dir)
                    if _host_path_length(staging_target / relative) >= publication_limit:
                        raise ValueError(f"Skill '{skill_name}' cannot be published: the temporary publication path for '{relative.as_posix()}' is too long for this filesystem")
                try:
                    shutil.copytree(skill_dir, staging_target)
                    _move_staged_skill_into_reserved_target(staging_target, target)
                except OSError as exc:
                    if exc.errno == errno.ENAMETOOLONG or getattr(exc, "winerror", None) == 206:
                        raise ValueError(f"Skill '{skill_name}' cannot be published: the path is too long for this filesystem") from exc
                    raise
            make_skill_written_path_sandbox_readable(custom_dir, target)

    def delete_custom_skill(self, name: str, *, history_meta: dict | None = None) -> None:
        self.validate_skill_name(name)
        self.ensure_custom_skill_is_editable(name)
        target = self.get_custom_skill_dir(name)
        if history_meta is not None:
            prev_content = self.read_custom_skill(name)
            try:
                self.append_history(name, {**history_meta, "prev_content": prev_content})
            except OSError as e:
                if not isinstance(e, PermissionError) and e.errno not in {errno.EACCES, errno.EPERM, errno.EROFS}:
                    raise
                logger.warning(
                    "Skipping delete history write for custom skill %s due to readonly/permission failure; continuing with skill directory removal: %s",
                    name,
                    e,
                )
        removal = ((SkillCategory.CUSTOM, Path(name)),)
        with self._skill_projection_mutation(remove=removal, names=(name,)):
            if target.is_symlink():
                # An operator-linked package (see
                # ``_is_external_skill_directory_symlink``): the skill is the
                # link, and the external tree is not ours to delete.
                # ``shutil.rmtree`` refuses symlinks, so unlink instead.
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)

    def _skill_projection_mutation(
        self,
        *,
        remove: tuple[tuple[SkillCategory, Path], ...] = (),
        remove_names: tuple[str, ...] = (),
        names: tuple[str, ...] = (),
    ):
        if getattr(self, "user_id", None) is None:
            from deerflow.skills.projection import _projection_lock

            return _projection_lock(self.get_skills_root_path() / "custom")
        from deerflow.skills.projection import skill_projection_mutation

        return skill_projection_mutation(self, "user", remove=remove, remove_names=remove_names, mutation_names=names)

    def append_history(self, name: str, record: dict) -> None:
        self.validate_skill_name(name)
        payload = {"ts": datetime.now(UTC).isoformat(), **record}
        # A record and its LF terminator are appended whole, under the history
        # file's own lock. Appenders in other threads and processes do not always
        # share a mutation lock, and a record holding two SKILL.md revisions
        # outgrows the text-file buffer: a separate terminator write let another
        # record land between a record and its "\n", and read_history then
        # rejected the joined line for good. Encoding first leaves no file
        # behind on failure.
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        history_path = self.get_skill_history_file(name)
        history_path.parent.mkdir(parents=True, exist_ok=True)
        # JSONL records are LF-delimited on every host (O_BINARY: no Windows
        # translation): a translated record boundary made read_history and any
        # raw-byte reader describe different revisions of the same entry.
        fd = os.open(history_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o666)
        try:
            # The lock spans the retries: a short write (a full disk, a signal)
            # continues with the rest rather than dropping the tail, and no other
            # writer's record can land inside this one meanwhile.
            with locked_history_file(fd):
                remaining = memoryview(data)
                while remaining:
                    remaining = remaining[os.write(fd, remaining) :]
        finally:
            os.close(fd)

    def read_history(self, name: str) -> list[dict]:
        self.validate_skill_name(name)
        history_path = self.get_skill_history_file(name)
        try:
            history_file = history_path.open(encoding="utf-8")
        except FileNotFoundError:
            return []
        # Shared with other readers, but not with an append: a record whose
        # write is still being retried would otherwise read as a torn tail.
        with history_file, locked_history_file(history_file.fileno(), shared=True):
            text = history_file.read()
        records: list[dict] = []
        # JSONL boundaries are newlines, not Unicode separators inside JSON strings.
        for line in text.split("\n"):
            if not line.strip():
                continue
            records.append(json.loads(line))
        return records
